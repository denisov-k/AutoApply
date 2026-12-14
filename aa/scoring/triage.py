"""Быстрый разбор названий вакансий моделью вместо регулярки title_include.

Перед полной оценкой (Claude читает описание и пишет письмо) модель смотрит только названия, пачками по
BATCH, и по criteria.md решает, какие вакансии стоит оценить. Оставляет всё, что может подойти, на любом языке,
включая строки с несколькими ролями (Hacker News); отсекает явно чужие профессии и исключённые уровни.
Это на порядок дешевле полной оценки и не требует поддерживать регулярки под каждую профессию.
Бесплатные проверки остаются до разбора: исключённые работодатели, стоп-слова title_exclude, вилка ниже порога.
Выключить: [filters] title_triage = false (тогда снова регулярка title_include). Сбой модели: регулярка.
"""
from __future__ import annotations

import logging
import re

from aa.core import PROFILE, Vacancy
from aa import llm

log = logging.getLogger("aa.scoring.triage")
BATCH = 150
MODEL = "haiku"
PROMPT = """Ты помогаешь кандидату искать работу. Ниже его критерии и список вакансий: только названия, компания и место.
Реши, какие вакансии стоит прочитать подробно (следующим шагом их оценят по полному описанию).

Оставляй всё, что МОЖЕТ подойти по criteria.md: целевые и смежные роли, руководящие роли в его области, на любом
языке, строки с несколькими ролями, если подходит хоть одна. Отсекай только явно чужие профессии и то, что
criteria.md прямо исключает (например, уровень или направление). Сомневаешься — оставляй.

===== criteria.md =====
{criteria}

===== Вакансии (номер: название | компания | место) =====
{items}

Ответь только JSON-массивом номеров, которые оставить, например [0, 3, 7]. Если ни одной: []."""


def enabled(cfg: dict) -> bool:
    return bool(cfg.get("filters", {}).get("title_triage", True))


def _line(i: int, v: Vacancy) -> str:
    title = v.title if v.source != "tg" else (v.description or v.title)[:200]
    title = re.sub(r"\s+", " ", title or "").strip()[:200]
    return f"{i}: {title} | {(v.company or '')[:60]} | {(v.location or '')[:60]}"


def keep(vacs: list[Vacancy], tag: str = "triage") -> set[str] | None:
    """id вакансий, которые стоит оценить. None: модель не ответила (тогда работает регулярка)."""
    crit = PROFILE / "criteria.md"
    criteria = crit.read_text(encoding="utf-8")[:6000] if crit.exists() else ""
    out: set[str] = set()
    for start in range(0, len(vacs), BATCH):
        part = vacs[start:start + BATCH]
        r = llm.run(PROMPT.format(criteria=criteria, items="\n".join(_line(i, v) for i, v in enumerate(part))),
                    f"{tag}{start}", timeout=300, model=MODEL, check=False)
        try:
            idx = llm.extract_json(r.text) if r.ok else None
        except Exception as e:  # noqa: BLE001
            log.warning("разбор названий: ответ модели без JSON, остаётся регулярка: %s", e)
            idx = None
        if not isinstance(idx, list):
            log.warning("разбор названий: нет ответа модели (%s)", r.error[:200] if not r.ok else "не JSON")
            return None
        out |= {part[int(i)].id for i in idx if str(i).isdigit() and int(i) < len(part)}
    return out
