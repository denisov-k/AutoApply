"""Карточки вакансии и ответа работодателя для сообщений в Telegram: текст и кнопки. Только отрисовка, без логики бота;
их показывают очередь, конвейер и вакансии по ссылке."""
from __future__ import annotations

import json
import os

from aa import telegram
from aa.collectors.registry import TITLES as SOURCE_NAMES   # названия источников из реестра
from aa.apply.route import EMAIL_RE, apply_route
from aa.i18n import tr


def forms_howto() -> str:
    """Подсказка для форм в Chrome. AA_SSH в .env: ваша команда подключения к серверу (например ssh root@1.2.3.4)."""
    ssh = telegram.esc(os.environ.get("AA_SSH") or tr("ssh [ваш сервер]"))
    return (tr("Чтобы заполнить формы, напишите Claude на компьютере (в приложении Claude, нужен Claude in Chrome):\n<code>Заполни формы autoapply. Инструкция: {p0} cat /opt/autoapply/app/prompts/chrome_forms.md</code>\nClaude заполнит формы во вкладках Chrome. Что сервер не отправил сам, отправляете вы.", p0=ssh))


def vacancy_card(row) -> tuple[str, list]:
    b = json.loads(row["brain"] or "{}")
    sal = b.get("salary_text") or ""
    lines = [
        f"<b>{telegram.esc(b.get('title') or row['title'])}</b>",
        f"{telegram.esc(b.get('company') or row['company'])} · {SOURCE_NAMES.get(row['source'], row['source'])} · score {row['score']}",
    ]
    if sal:
        lines.append(f"💰 {telegram.esc(sal)}")
    lines.append(f"🧭 {telegram.esc(b.get('reason'))}")
    if b.get("uncovered"):
        lines.append(tr("⚠️ не покрыто: {p0}", p0=telegram.esc(', '.join(b['uncovered'][:4]))))
    if row["status_reason"] and row["status_reason"] != (b.get("reason") or "")[:300]:   # не повторять причину оценки
        lines.append(f"ℹ️ {telegram.esc(row['status_reason'])}")
    contact = b.get("contact") or row["contact"]
    extra = json.loads(row["extra"] or "{}")
    route = apply_route(row)
    lines.append(f"🔗 {telegram.esc(extra.get('post') or row['url'])}")
    if route == "dm":
        from aa.apply.tg_dm import recruiter_username
        user = recruiter_username(f"{row['contact'] or ''} {b.get('contact') or ''}", extra.get("channel", ""))
        lines.append(tr("✈️ Отклик: написать в Telegram @{p0}", p0=telegram.esc(user)))
    elif route == "form":
        url = extra.get("apply_url") or row["url"]
        lines.append(tr("📝 Отклик: форма на сайте, в очереди для Chrome (/forms)"))
        if url != (extra.get("post") or row["url"]):
            lines.append(telegram.esc(url))
        if extra.get("platform_apply"):
            lines.append(tr("🏢 Отклик только на {p0}: их правила запрещают автоматический отклик, откройте ссылку и отправьте сами, письмо ниже.", p0=telegram.esc(extra['platform_apply'])))
        if extra.get("thin"):
            lines.append(tr("⚠️ Сайт не отдал описание боту: оценка только по названию, письмо общее. Проверьте вакансию по ссылке."))
    elif route == "hh":
        from aa.apply.route import hh_link_id
        lines.append(tr("🤖 Отклик: бот сам откликнется на hh в рабочие часы (https://hh.ru/vacancy/{p0})", p0=hh_link_id(row)))
    elif route == "email":
        m = EMAIL_RE.search(f"{row['contact'] or ''} {b.get('contact') or ''}")
        lines.append(tr("📧 Отклик: письмо на {p0}", p0=telegram.esc(m.group(0) if m else contact)))
    elif route == "none":
        lines.append(tr("❓ Способ отклика в посте не найден, откройте пост") + (tr(" (контакты: {p0})", p0=telegram.esc(contact)) if contact else ""))
    lines.append(f"\n<pre>{telegram.esc(row['letter'])}</pre>")
    rid = row["rowid"]
    if row["source"] == "hh":
        buttons = [[(tr("✅ Откликнуться"), f"v:send:{rid}"), (tr("✏️ Править"), f"v:edit:{rid}"), ("⏭", f"v:skip:{rid}")]]
    else:
        buttons = [[(tr("✅ Отправил"), f"v:done:{rid}"), (tr("✏️ Править"), f"v:edit:{rid}"), ("⏭", f"v:skip:{rid}")]]
    return "\n".join(lines), buttons


def chat_card(row) -> tuple[str, list]:
    text = (tr("💬 <b>Чат hh: {p0}</b>\n{p1}\n\nЧерновик ответа:\n<pre>{p2}</pre>", p0=telegram.esc(row['vacancy']), p1=telegram.esc(row['question'])[-1500:], p2=telegram.esc(row['answer'])))
    key = f"{row['chat_id']}:{row['message_id']}"
    return text, [[(tr("✅ Отправить"), f"c:send:{key}"), (tr("✏️ Править"), f"c:edit:{key}"), ("⏭", f"c:skip:{key}")]]


# ------------------------------------------------------------------ меню очереди: одно сообщение, листается кнопками

# фильтр меню -> способы отклика (apply_route)
# подписи короткие: на телефоне в ряду из четырёх кнопок помещается около 8 знаков
