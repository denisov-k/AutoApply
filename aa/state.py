"""Реестр ключей хранилища kv (таблица kv в базе): что лежит под ключом, чей он, свой ли у каждого профиля.

Ключ — имя или «префикс:хвост» (хвост — номер вакансии, сообщения, сайта и т.п.). Неизвестный ключ хранилище
пишет в журнал (aa/core.py), тест tests/test_core.py сверяет все ключи в коде с этим списком. Новый ключ: строка ниже.
Модуль без импортов: его читает core.
"""
from __future__ import annotations

# префикс: (модуль-владелец, что хранит, свой у каждого профиля)
KEYS: dict[str, tuple[str, str, bool]] = {
    # бот: ожидания ответа, капча, getUpdates
    "await_edit": ("bot/router", "чего бот ждёт от владельца текстом: «вид:ключ» (aa/bot/router.awaiting)", False),
    "await_captcha": ("hh", "hh ждёт ответа на капчу (идентификатор)", False),
    "captcha_answer": ("bot/router", "ответ владельца на капчу hh", False),
    "tg_offset": ("bot/router", "последний обработанный update_id Telegram", False),
    "alert": ("telegram", "когда последний раз слали разовое предупреждение alert_once", False),
    "ui_lang": ("i18n", "язык интерфейса", False),
    "mode_live": ("core", "боевой режим включён из бота", False),
    "llm_provider": ("llm", "выбранный в боте провайдер модели", False),
    "llm_session": ("llm", "id разговора Claude Code по тегу (продолжение разговора)", False),
    "key_asked": ("keys", "когда последний раз просили ключ API у владельца", False),
    "answers_md": ("answers", "отпечаток profile/answers.md, совпадающий с базой ответов (правку руками видно по нему)", False),
    # профили
    "profile_active": ("profiles", "активный профиль", False),
    "profiles_enabled": ("profiles", "профили «в работе»", False),
    "profile_kv": ("profiles", "сохранённые ключи профиля (свои у каждого) по имени профиля", False),
    "profile_requeued": ("profiles", "сколько вакансий поставлено на оценку при переключении", False),
    "profile_countries": ("bot/profile_wizard", "страны из анкеты профиля", True),
    # мастер настройки и анкеты
    "setup_skipped": ("bot/setup_wizard", "пропущенные шаги мастера", False),
    "setup_mail": ("bot/setup_wizard", "черновик настройки почты", False),
    "setup_hh_code": ("bot/setup_wizard", "код входа в hh из бота", False),
    "setup_tg_2fa": ("bot/setup_wizard", "пароль 2FA Telegram на время входа", False),
    "setup_profile": ("bot/profile_wizard", "ответы анкеты профиля", False),
    "setup_profile_draft": ("bot/profile_wizard", "черновик criteria.md", False),
    "setup_profile_search": ("bot/profile_wizard", "черновик search.toml", False),
    "setup_profile_countries": ("bot/profile_wizard", "страны в анкете профиля", False),
    "setup_facts_src": ("bot/facts_wizard", "текст резюме для фактов", False),
    "setup_facts_draft": ("bot/facts_wizard", "черновик facts.md", False),
    "setup_facts_lang": ("bot/facts_wizard", "язык резюме", False),
    # зарплаты и курсы
    "salary_floors": ("scoring/salary", "пороги зарплаты по рынкам", False),
    "salary_snap": ("scoring/salary", "выборки зарплат по рынкам", False),
    "salary_countries": ("scoring/salary", "страны для порогов и источников (/salary)", True),
    "salary_pending": ("scoring/salary_dialog", "предложенные, ещё не принятые пороги", False),
    "salary_asked": ("scoring/salary_dialog", "когда спрашивали страны", True),
    "salary_checked_at": ("scoring/salary_dialog", "когда проверяли пороги", False),
    "salary_proposed_at": ("scoring/salary_dialog", "когда предлагали пороги", False),
    "salary_key_asked": ("scoring/salary_dialog", "когда просили ключ Adzuna", False),
    "fx_rates": ("rates", "свежие курсы валют", False),
    "fx_at": ("rates", "когда скачаны курсы", False),
    # hh
    "hh_login_fails": ("hh", "неудачные входы в hh подряд", False),
    "resume_touch_at": ("hh", "когда поднимали резюме", False),
    "neg_seen": ("hh", "статус отклика hh, о котором уже сообщили", False),
    "chats_fail_alert": ("replies/hh_chats", "когда предупреждали о сбое чатов hh", False),
    # отклики
    "digest": ("digest", "строки общей сводки до отправки (формы, итоги прогона)", False),
    "digest_shots": ("digest", "скриншоты отправленных форм для кнопки «📷» по номеру сводки", False),
    "forms_seen": ("apply/webforms", "последний исход формы, о котором сообщили (повтор — не чаще раза в сутки)", False),
    "mail_card": ("replies/inbox", "сообщение бота с карточкой письма (закрыть, когда придёт письмо новее)", False),
    "blocked_hosts": ("apply/webforms", "сайты, закрытые для браузера сервера", False),
    "site_login": ("apply/webforms", "проверка входа на сайт", False),
    "form_blocked": ("apply/hr_forms", "анкета HR требует входа в Google", False),
    "form_draft": ("apply/hr_forms", "черновик ответов на анкету HR", False),
    "owner_q": ("apply/owner", "открытый вопрос владельцу из формы", False),
    "owner_a": ("apply/owner", "ответ владельца на вопрос", False),
    "owner_wait": ("apply/owner", "сообщение с вопросом, на который ждём ответ", False),
    "owner_done": ("apply/owner", "вопрос уже закрыт", False),
    "form_skip": ("apply/owner", "владелец ответил «пропусти» на вопрос формы: снять вакансию из очереди", False),
    "alert_subs": ("apply/subscribe", "подписки бота на рассылки", False),
    "alerts_consent": ("apply/subscribe", "согласие владельца подписываться", False),
    "alert_suggestions": ("apply/subscribe", "подобранные рассылки профиля", True),
    "dm_user": ("apply/tg_dm", "кому из рекрутёров написали", False),
    "dm_more": ("apply/tg_dm", "дополнение к сообщению рекрутёру", False),
    "dm_ping": ("apply/tg_dm", "напоминание рекрутёру", False),
    "dm_reply": ("apply/tg_dm", "ответ рекрутёра, о котором уже сообщили", False),
    "dm_times": ("apply/tg_dm", "время последних сообщений (лимит в час)", False),
    "dm_pause_until": ("apply/tg_dm", "пауза сообщений после ограничения Telegram", False),
    "tg_kind": ("apply/tg_dm", "человек это или канал (по публичной странице)", False),
    # после отклика
    "inbox": ("replies/inbox", "последнее прочитанное письмо по папке", False),
    "interview_prep": ("replies/interview", "подготовка к собеседованию по вакансии", False),
    "interview_reminders": ("replies/interview", "отправленные напоминания о собеседованиях", False),
    "fu": ("replies/followups", "напоминание работодателю без ответа", False),
    "insights_sent": ("report", "когда слали итоги недели", False),
    # подбор источников
    "ch_added": ("discovery/channels", "канал добавлен подбором", False),
    "ch_pending": ("discovery/channels", "канал ждёт проверки", False),
    "ch_rejected": ("discovery/channels", "канал отклонён", False),
    "co_pending": ("discovery/companies", "компании в очереди подбора", True),
    "co_rejected": ("discovery/companies", "компания отклонена (свой отказ у профиля)", False),
}


def prefix(key: str) -> str:
    return key.split(":", 1)[0]


def known(key: str) -> bool:
    return prefix(key) in KEYS


def per_profile() -> tuple[str, ...]:
    """Ключи, свои у каждого профиля: при переключении сохраняются и восстанавливаются (aa/profiles)."""
    return tuple(k for k, (_, _, own) in KEYS.items() if own)
