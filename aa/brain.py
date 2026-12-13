"""Оценка вакансий, сопроводительные и ответы HR-ботам через Claude Code (claude -p, по подписке)."""
from __future__ import annotations

import json
import logging
import re

from .core import PROFILE, ROOT, Vacancy

log = logging.getLogger("aa.brain")


class BrainError(RuntimeError):
    pass


def _profile() -> str:
    """Профиль кандидата: facts.md (факты), criteria.md (что ищем), tone.md (стиль), resume-versions.md (по желанию)."""
    parts = []
    for name in ("facts.md", "criteria.md", "tone.md"):
        p = PROFILE / name
        if not p.exists():
            raise BrainError(f"нет profile/{name}: скопируйте profile/{name.replace('.md', '.example.md')} и заполните")
        parts.append(f"===== {name} =====\n" + p.read_text(encoding="utf-8"))
    rv_path = PROFILE / "resume-versions.md"
    if rv_path.exists():
        # В промпт идут только заголовки версий и «О себе»: этого достаточно для выбора версии
        heads = re.findall(r"## Версия [ABC].*?(?=\n---|\Z)", rv_path.read_text(encoding="utf-8"), flags=re.S)
        parts.append("===== Версии резюме на hh =====\n" + "\n\n".join(h[:1800] for h in heads))
    return "\n\n".join(parts)


def _claude_health(failed: bool, text: str) -> None:
    from . import llm
    llm.health(failed, text)


def _claude(prompt: str, tag: str, timeout: int = 1200, tools: str = "") -> str:
    """Вызов модели через aa/llm.py; при неудаче BrainError (как раньше)."""
    from . import llm
    r = llm.run(prompt, tag, timeout=timeout, tools=tools or None, check=False)
    if not r.ok:
        raise BrainError(r.error)
    return r.text


def _extract_json(text: str):
    m = re.search(r"```(?:json)?\s*(.+?)```", text, flags=re.S)
    if m:
        text = m.group(1)
    start = min([i for i in (text.find("["), text.find("{")) if i >= 0], default=-1)
    end = max(text.rfind("]"), text.rfind("}"))
    if start < 0 or end < 0:
        raise BrainError("в ответе нет JSON")
    raw = text[start:end + 1]
    try:
        return _humanize(json.loads(raw))
    except json.JSONDecodeError:
        return _humanize(json.loads(_balance(raw)))   # модель изредка ставит лишнюю или не ту закрывающую скобку


def _balance(raw: str) -> str:
    """Убрать закрывающие скобки, которым нет пары, и дописать недостающие (вне строк)."""
    out, stack, in_str, esc = [], [], False, False
    pairs = {"}": "{", "]": "["}
    for ch in raw:
        if in_str:
            out.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append(ch)
        elif ch in "}]":
            if not stack or stack[-1] != pairs[ch]:
                continue   # лишняя или чужая закрывающая скобка
            stack.pop()
        out.append(ch)
    return "".join(out) + "".join("}" if c == "{" else "]" for c in reversed(stack))


HUMAN_RULE = ("\nСТИЛЬ ТЕКСТОВ (letter/answer): пиши как живой человек в мессенджере. НИКАКИХ тире «—» и «–» и стрелок «→», "
              "вместо них запятая, точка или двоеточие. Без кавычек-ёлочек, без маркированных списков, без «Кроме того», "
              "«Также хочу отметить», «Буду рад обсудить детали». Обычные короткие фразы.\n"
              "Признаки ИИ-текста, которых быть НЕ должно: перечисление трёх и больше технологий или задач через запятую; "
              "проценты и метрики ради впечатления; связки «это как раз», «именно этим я и занимаюсь», «это пересечение моего опыта»; "
              "пересказ требований вакансии их же словами; одинаковое начало и одинаковая концовка у разных писем; "
              "вопросы про их продукт, платформу, команду или процессы в конце письма (в письмах их не задавать совсем). "
              "Лучше проще и короче, чем гладко и полно.\n")


def _human_text(s: str) -> str:
    """Убирает типичные маркеры ИИ-текста: длинные/средние тире, ёлочки, двойные пробелы."""
    s = re.sub(r"(\d)\s*[–—]\s*(\d)", r"\1-\2", s)          # 3–4 → 3-4
    s = re.sub(r"\s*[—–]\s*", ", ", s)                       # остальные тире → запятая
    latin = len(re.findall(r"[A-Za-z]", s)) > len(re.findall(r"[А-Яа-яЁё]", s))
    s = re.sub(r"\s*(→|->)\s*", " to " if latin else " до ", s)
    s = s.replace("«", "\"").replace("»", "\"")
    s = re.sub(r",\s*([.!?,:])", r"\1", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    return s


def _humanize(obj):
    if isinstance(obj, dict):
        return {k: (_human_text(v) if isinstance(v, str) and k in ("letter", "answer", "text", "value") else _humanize(v))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [_humanize(x) for x in obj]
    return obj


SCORE_PROMPT = """Ты карьерный агент кандидата, его профиль ниже. Оцени вакансии и напиши сопроводительные письма.
Ответь ТОЛЬКО JSON-массивом (без пояснений вокруг), по одному объекту на вакансию, в том же порядке.

ЧТО ИЩЕМ, деньги, формат, города, языки и что НЕ подходит: строго по criteria.md. Это главный источник для score.
Если вилка не указана, оценивай по уровню роли, масштабу компании и обязанностям. Свою зарплату в письме НЕ называть.
Шкала score (калибровка обязательна):
 85-100: целевая роль из criteria.md, уровень и формат подходят, стек или ключевые навыки совпадают, вилка ок или не указана при сильной роли;
 70-84: хорошая роль, 1-2 обязательных требования не покрыты, но есть смежный опыт; откликаться стоит;
 55-69: сомнительно, заметный мисматч по стеку или навыкам, уровню или формату;
 0-54: не наша вакансия (в том числе всё, что criteria.md прямо исключает).
Отсутствие вилки само по себе НЕ снижает score для руководящих ролей.
{salary_rule}
Для source=tg отсекай только явный мисматч (уровень ниже нужного, чужой стек или профиль, вилка явно ниже порога, не вакансия).
Дайджест с несколькими вакансиями в одном посте: оцени самую подходящую роль и пиши письмо под неё (укажи её в title).
Для Telegram-постов: если это не вакансия (новость, реклама курсов, резюме соискателя, «ищу работу»), is_vacancy=false.

Как работают фильтры работодателей (важно): ИИ-помощник hh извлекает из вакансии до 6 обязательных и 4 желательных
критериев и сравнивает с РЕЗЮМЕ. Если в профиле есть версии резюме A/B/C, выбери ту, которая лучше покрывает
обязательные критерии (если версия одна, всегда A), и перечисли, какие критерии покрыты, а какие нет.

Языки кандидата и уровни: раздел «Языки» в criteria.md (если его нет, по facts.md; если нигде нет: русский и английский).
Если работа требует языка, которым кандидат не владеет на нужном уровне (вакансия целиком на нём и английский
не упомянут как рабочий, или язык прямо указан в требованиях), score не выше 40.
Письмо (поле letter): строго по правилам tone.md, только факты из facts.md. Язык письма: язык вакансии, если
кандидат владеет им на уровне B2 и выше (или «свободно», «родной»); иначе английский, если кандидат им владеет и
вакансия его допускает; иначе letter = "". Если criteria.md требует писать только на одном языке, следуй ему.
Поле lang: двухбуквенный код языка письма (ru, en, nl, de, ...).
Без ссылок. Письмо должно читаться как сообщение, которое человек набрал сам за пару минут, а не как текст ИИ.
Первая фраза всегда называет вакансию (роль и компанию, если известна). Где увидел вакансию, не писать.
Дальше жёсткой схемы нет: порядок фраз и концовку меняй от письма к письму, как требует tone.md.
Свои пробелы НЕ называть («нет опыта», «скажу прямо» запрещено), внутренний жаргон не писать.
Виза: если по criteria.md и facts.md кандидату для ЭТОЙ вакансии нужна виза или разрешение на работу (работа на
месте или с переездом в страну, где у него нет права работать), одной простой фразой скажи, что нужна рабочая виза
(например, Blue Card в Германии), и спроси, помогает ли компания с ней. Если вакансия сама пишет, что оформляет
визу, вопрос не задавай, достаточно упомянуть. Для удалённой работы из своей страны и для стран, где право на работу
у кандидата есть, про визу не писать.
Для source=tg письмо — короткое первое сообщение рекрутеру в личку (300–500 знаков). {resume_rule}
Письмо не на русском: по разделу tone.md «Письма на английском» (или разделу для этого языка, если он есть), подпись: имя кандидата латиницей (SMTP_NAME_EN или из facts.md).
Для остальных источников (ats, hn, cryptojobslist, getmatch, habr и т.п.) письмо — сопроводительное для формы на сайте.
ДЛИНА ЖЁСТКО: hh не больше 800 знаков, tg не больше 500, сайты не больше 1000, считая подпись. Длиннее — сократи, убрав подкрепляющий кейс.
Кейсов не больше двух, и оба должны отвечать на требования ЭТОЙ вакансии: опыт из другой области (например, блокчейн
в вакансии без блокчейна, мобильная разработка в вакансии без мобилок) не упоминать.
Если is_vacancy=false или score < 60 — letter = "". Исключение: owner_request=true (вакансию прислал сам кандидат) —
письмо пиши всегда, а оценку и причину ставь честно, как обычно.

Схема объекта:
{"id": "<id>", "is_vacancy": true, "role_family": "head|lead|ic|ai|other",
 "company": "<если удалось понять>", "title": "<нормализованное название>",
 "remote_ok": true, "salary_ok": "yes|no|unknown", "salary_text": "<как в вакансии или ''>",
 "must_have": ["..."], "covered": ["..."], "uncovered": ["..."], "red_flags": ["..."],
 "market": "<код страны ISO, по меркам которой платит работодатель: RU, KZ, US, NL...; для удалёнки страна компании; '' если не понять>",
 "score": 0-100, "resume_variant": "A|B|C", "lang": "ru|en|nl|...", "reason": "<1–2 предложения по-русски>",
 "letter": "<текст письма>", "contact": "<для tg: кому писать, из текста поста>"}

===== ПРОФИЛЬ =====
{profile}

===== ВАКАНСИИ =====
{vacancies}
"""


def score_batch(batch: list[Vacancy], tag: str) -> list[dict]:
    items = []
    for v in batch:
        items.append({
            "id": v.id, "source": v.source, "title": v.title, "company": v.company,
            "salary": {"from": v.salary_from, "to": v.salary_to, "currency": v.currency, "period": v.salary_period},
            "location": v.location, "remote": v.remote, "contact": v.contact,
            "description": v.description[:3500],
            **({"owner_request": True} if v.extra.get("owner_request") else {}),
        })
    # «Резюме во вложении» только если PDF реально есть (его прикладывает tg_dm при auto_dm)
    resume_rule = ("PDF-резюме система прикладывает к этому же сообщению: перед подписью одна фраза «Резюме во вложении.»"
                   if (ROOT / "profile" / "resume.pdf").exists()
                   else "Про резюме, вложения и файлы в письме ничего не писать.")
    from .core import load_config
    from .salary import all_floors, floors
    cfg = load_config()
    base, strong = floors(cfg)
    all_rates = cfg.get("salary", {}).get("rates_to_rub", {})
    used = {(v.currency or "").upper() for v in batch} | {"USD", "EUR"}   # только валюты этой пачки, не все 160
    rates = ", ".join(f"{k} = {round(all_rates[k], 4)} ₽" for k in sorted(used) if k in all_rates and k not in ("RUR", "RUB"))
    by_market = "".join(f"; {mk}: {f.get('base')} и {f.get('strong') or f.get('base')}" for mk, f in all_floors(cfg).items())
    salary_rule = (f"Пороги зарплаты, верх вилки в ₽ в месяц (курсы: {rates}), общий минимум и для руководящих ролей "
                   f"(role_family head или lead), по рынку вакансии (поле market): по умолчанию {base} и {strong}{by_market}. "
                   f"Если верх вилки явно ниже порога для этой роли и рынка (или ниже порога из criteria.md, если он выше), "
                   f"score не выше 40.")
    prompt = (SCORE_PROMPT + HUMAN_RULE).replace("{resume_rule}", resume_rule).replace("{salary_rule}", salary_rule).replace("{profile}", _profile()).replace(
        "{vacancies}", json.dumps(items, ensure_ascii=False, indent=1))
    data = _extract_json(_claude(prompt, tag))
    if isinstance(data, dict):
        data = data.get("items") or [data]
    by_id = {d.get("id"): d for d in data if isinstance(d, dict)}
    return [by_id.get(v.id) or {"id": v.id, "score": 0, "reason": "нет ответа ИИ", "is_vacancy": False} for v in batch]


CHAT_PROMPT = """Ты отвечаешь от имени кандидата (профиль ниже) в чатах hh.ru и Telegram по его откликам.
Ответь ТОЛЬКО JSON-массивом, по объекту на чат: {"chat_id": <id>, "needs_human": true|false, "reject": true|false, "why": "<почему нужен человек, по-русски>", "answer": "<текст ответа>", "form_url": "<ссылка на анкету или ''>"}.
Собеседник: HR-бот, живой HR или рекрутер; отвечаешь в любом случае сам, кандидат это разрешил.

Правила:
- Автоответ или уведомление без вопроса («изучим резюме», «передали работодателю», «вернёмся с фидбеком», просьба проголосовать
  в рейтинге, рассылка/реклама) — answer = "" и needs_human=false: ничего не пишем.
- Просьба заполнить анкету / гугл-форму по ссылке — answer = «Спасибо, заполню анкету сегодня.», form_url = ссылка, needs_human=false.
- Вопрос, которого нет в профиле (например, «удобно ли созвониться в четверг в 15:00?»), — соглашайся: собеседования в любое время.
- Чат с is_bot=true — автоматическая анкета работодателя на hh («Работодатель подготовил несколько вопросов»): она
  принимает только короткий ответ на свой последний вопрос и повторяет вопрос, если ответ длинный. answer — ТОЛЬКО
  «Да» или «Нет», число или один из вариантов, названных в вопросе, без приветствия и пояснений. Ответ по фактам
  facts.md и criteria.md; если из них ответ не следует однозначно (например, переезд в страну, о которой в профиле
  ничего нет), needs_human=true, а в answer предложи короткий вариант.
- Вопросы по опыту/навыкам от живого человека (is_bot=false) — ответь развёрнуто (3–6 предложений на вопрос), по фактам facts.md, с цифрами.
  Если такого опыта нет — не выдумывай и не начинай с «нет»: одной фразой назови ближайший опыт из facts.md и что он дал. needs_human=false.
- Зарплата, сроки выхода, оформление, офис/гибрид, переезд, удобное время: отвечай сам по разделу «Условия» facts.md. needs_human=false.
  Сумму выбирай по правилам раздела «Зарплата в ответах» из criteria.md. Формулировка: «Ориентируюсь на <сумма> на руки, готов обсудить в зависимости от задач».
- Приглашение на интервью — needs_human=false, answer: поблагодари и скажи, что готов в любое удобное время, попроси предложить слот или ссылку на календарь.
- Отказ, вакансия закрыта, выбрали другого кандидата — reject=true, needs_human=false, answer = "": ничего не пишем.
  Во всех остальных случаях reject=false.
- needs_human=true ТОЛЬКО если: оффер, договор/документы, просьба прислать паспорт или личные данные, большое тестовое задание на несколько дней,
  или совсем нестандартная ситуация. Черновик answer всё равно подготовь.
- Никаких ссылок, ничего из раздела «Не разглашать» в facts.md, язык ответа = язык собеседника.

===== ПРОФИЛЬ =====
{profile}

===== ЧАТЫ =====
{chats}
"""


def answer_chats(chats: list[dict]) -> list[dict]:
    if not chats:
        return []
    prompt = (CHAT_PROMPT + HUMAN_RULE).replace("{profile}", _profile()).replace(
        "{chats}", json.dumps(chats, ensure_ascii=False, indent=1))
    data = _extract_json(_claude(prompt, "chats"))
    return data if isinstance(data, list) else [data]


TEST_PROMPT = """Ты заполняешь тест/анкету при отклике на вакансию «{title}» от имени кандидата (профиль ниже).
Ответь ТОЛЬКО JSON-объектом {"<task_id>": "<ответ>"}:
- для вопроса с вариантами — id выбранного варианта (честный ответ по фактам профиля);
- для открытого вопроса — текст 1–4 предложения, только по facts.md, без выдуманных фактов, без ссылок;
  если опыта нет — не выдумывай, сразу ближайший смежный опыт из facts.md (без «нет опыта»);
- зарплата, сроки выхода, оформление, формат работы — по разделу «Условия» facts.md
  (сумма зарплаты по разделу «Зарплата в ответах» из criteria.md);
- если в вопросе просят перейти по внешней ссылке или заполнить гугл-форму — ответь, что готов обсудить на созвоне.

===== ПРОФИЛЬ =====
{profile}

===== ВОПРОСЫ =====
{questions}
"""


def answer_test(title: str, questions: list[dict]) -> dict:
    prompt = ((TEST_PROMPT + HUMAN_RULE).replace("{title}", title).replace("{profile}", _profile())
              .replace("{questions}", json.dumps(questions, ensure_ascii=False, indent=1)))
    data = _extract_json(_claude(prompt, "test", timeout=600))
    return {str(k): v for k, v in data.items()} if isinstance(data, dict) else {}
