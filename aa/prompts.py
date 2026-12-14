"""Подсказки модели (тексты задач для Claude и других моделей) — файлы prompts/<имя>.md.

Свой вариант без правки кода: положить файл с тем же именем в profile/prompts/ (например, другой стиль писем или
критерии оценки под другую профессию). Шаблоны с {полями} подставляет вызывающий код (.format или .replace).
"""
from __future__ import annotations

from aa.core import PROFILE, ROOT


def path(name: str):
    """Файл подсказки: свой из profile/prompts/, иначе из prompts/ репозитория."""
    own = PROFILE / "prompts" / f"{name}.md"
    return own if own.exists() else ROOT / "prompts" / f"{name}.md"


def load(name: str) -> str:
    return path(name).read_text(encoding="utf-8")
