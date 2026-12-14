"""Оценка вакансий, сопроводительные и ответы HR-ботам через Claude Code (claude -p, по подписке)."""
from __future__ import annotations

import json
import logging
import re

from aa.core import PROFILE, ROOT, Vacancy, load_config
from aa.llm import LLMError, ask, extract_json
from aa import llm
from aa import prompts

log = logging.getLogger("aa.scoring.brain")


class BrainError(LLMError):
    pass


def profile_text() -> str:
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
    llm.health(failed, text)


def score_batch(batch: list[Vacancy], tag: str, cfg: dict | None = None) -> list[dict]:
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
    from aa.scoring.salary import all_floors, floors, fx_rates
    cfg = cfg or load_config()
    base, strong = floors(cfg)
    all_rates = fx_rates(cfg)
    used = {(v.currency or "").upper() for v in batch} | {"USD", "EUR"}   # только валюты этой пачки, не все 160
    rates = ", ".join(f"{k} = {round(all_rates[k], 4)} ₽" for k in sorted(used) if k in all_rates and k not in ("RUR", "RUB"))
    by_market = "".join(f"; {mk}: {f.get('base')} и {f.get('strong') or f.get('base')}" for mk, f in all_floors(cfg).items())
    salary_rule = (f"Пороги зарплаты, верх вилки в ₽ в месяц (курсы: {rates}), общий минимум и для руководящих ролей "
                   f"(role_family head или lead), по рынку вакансии (поле market): по умолчанию {base} и {strong}{by_market}. "
                   f"Если верх вилки явно ниже порога для этой роли и рынка (или ниже порога из criteria.md, если он выше), "
                   f"score не выше 40.")
    prompt = (prompts.load("score") + prompts.load("human_style")).replace("{resume_rule}", resume_rule).replace("{salary_rule}", salary_rule).replace("{profile}", profile_text()).replace(
        "{vacancies}", json.dumps(items, ensure_ascii=False, indent=1))
    data = extract_json(ask(prompt, tag))
    if isinstance(data, dict):
        data = data.get("items") or [data]
    by_id = {d.get("id"): d for d in data if isinstance(d, dict)}
    return [by_id.get(v.id) or {"id": v.id, "score": 0, "reason": "нет ответа ИИ", "is_vacancy": False} for v in batch]


def answer_chats(chats: list[dict]) -> list[dict]:
    if not chats:
        return []
    prompt = (prompts.load("chat_reply") + prompts.load("human_style")).replace("{profile}", profile_text()).replace(
        "{chats}", json.dumps(chats, ensure_ascii=False, indent=1))
    data = extract_json(ask(prompt, "chats"))
    return data if isinstance(data, list) else [data]


def answer_test(title: str, questions: list[dict]) -> dict:
    prompt = ((prompts.load("test_answers") + prompts.load("human_style")).replace("{title}", title).replace("{profile}", profile_text())
              .replace("{questions}", json.dumps(questions, ensure_ascii=False, indent=1)))
    data = extract_json(ask(prompt, "test", timeout=600))
    return {str(k): v for k, v in data.items()} if isinstance(data, dict) else {}
