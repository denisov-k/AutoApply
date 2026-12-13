"""Адаптеры языковых моделей OpenAI и Gemini (ЭКСПЕРИМЕНТАЛЬНО: написано по документации 12.2026, на настоящих
ключах ещё не проверено). Claude работает через Claude Code CLI в aa/llm/__init__.py, здесь только альтернативы.

Провайдер ведёт один разговор: send(user_text, files) → Turn(text, calls); results(calls) отправляет ответы
инструментов и возвращает следующий Turn. Инструменты задаёт aa/llm/agent.py: [{"name", "description", "parameters"}],
parameters — JSON Schema. web_search=True включает встроенный веб-поиск провайдера.

OpenAI: Responses API (POST /v1/responses), разговор продолжается через previous_response_id.
Gemini: generateContent, весь разговор (contents) отправляется каждый раз.
Места, которые по документации не удалось проверить однозначно, помечены «ПРОВЕРИТЬ».
"""
from __future__ import annotations

import base64
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

import httpx

TIMEOUT = 300


class ProviderError(RuntimeError):
    pass


@dataclass
class Call:
    id: str
    name: str
    args: dict


@dataclass
class Turn:
    text: str = ""
    calls: list[Call] = field(default_factory=list)
    raw: dict = field(default_factory=dict)


def _check(r: httpx.Response, who: str) -> dict:
    if r.status_code >= 400:
        raise ProviderError(f"{who} {r.status_code}: {r.text[:500]}")
    return r.json()


class OpenAIProvider:
    URL = "https://api.openai.com/v1/responses"

    def __init__(self, model: str, key: str | None = None, tools: list | None = None, web_search: bool = False,
                 instructions: str = "", previous_id: str | None = None):
        self.model, self.key = model, key or os.environ.get("OPENAI_API_KEY", "")
        self.tools = [{"type": "function", "name": t["name"], "description": t.get("description", ""),
                       "parameters": t["parameters"]} for t in tools or []]
        if web_search:
            self.tools.append({"type": "web_search"})
        self.instructions, self.previous_id = instructions, previous_id

    def _post(self, input_items) -> Turn:
        if not self.key:
            raise ProviderError("нет OPENAI_API_KEY")
        body = {"model": self.model, "input": input_items}
        if self.tools:
            body["tools"] = self.tools
        if self.instructions:
            body["instructions"] = self.instructions
        if self.previous_id:
            body["previous_response_id"] = self.previous_id
        r = httpx.post(self.URL, json=body, timeout=TIMEOUT, headers={"Authorization": f"Bearer {self.key}"})
        data = _check(r, "OpenAI")
        self.previous_id = data.get("id") or self.previous_id
        turn = Turn(raw=data)
        texts = []
        for item in data.get("output") or []:
            if item.get("type") == "message":
                texts += [c.get("text", "") for c in item.get("content") or [] if c.get("type") == "output_text"]
            elif item.get("type") == "function_call":
                try:
                    args = json.loads(item.get("arguments") or "{}")
                except ValueError:
                    args = {}
                turn.calls.append(Call(item.get("call_id") or item.get("id", ""), item.get("name", ""), args))
        turn.text = data.get("output_text") or "".join(texts)
        return turn

    def send(self, text: str, files: list[Path] | None = None) -> Turn:
        content = [{"type": "input_text", "text": text}]
        for f in files or []:
            content.append({"type": "input_file", "filename": f.name,
                            "file_data": "data:application/pdf;base64," + base64.b64encode(f.read_bytes()).decode()})
        return self._post([{"role": "user", "content": content}])

    def results(self, outputs: list[tuple[Call, str]]) -> Turn:
        return self._post([{"type": "function_call_output", "call_id": c.id, "output": out} for c, out in outputs])

    def state(self) -> dict:
        return {"previous_id": self.previous_id}


class GeminiProvider:
    URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

    def __init__(self, model: str, key: str | None = None, tools: list | None = None, web_search: bool = False,
                 instructions: str = "", contents: list | None = None):
        self.model, self.key = model, key or os.environ.get("GEMINI_API_KEY", "")
        self.tools = []
        if tools:
            # ПРОВЕРИТЬ: регистр типов в схеме (документация показывает и "object", и OBJECT)
            self.tools.append({"functionDeclarations": [
                {"name": t["name"], "description": t.get("description", ""), "parameters": t["parameters"]} for t in tools]})
        if web_search:
            self.tools.append({"googleSearch": {}})   # ПРОВЕРИТЬ: имя поля в generateContent
        self.instructions = instructions
        self.contents: list = contents or []

    def _post(self) -> Turn:
        if not self.key:
            raise ProviderError("нет GEMINI_API_KEY")
        body: dict = {"contents": self.contents}
        if self.tools:
            body["tools"] = self.tools
        if self.instructions:
            body["systemInstruction"] = {"parts": [{"text": self.instructions}]}
        r = httpx.post(self.URL.format(model=self.model), json=body, timeout=TIMEOUT,
                       headers={"x-goog-api-key": self.key})
        data = _check(r, "Gemini")
        cands = data.get("candidates") or []
        if not cands:
            raise ProviderError(f"Gemini: пустой ответ ({json.dumps(data.get('promptFeedback') or {}, ensure_ascii=False)[:200]})")
        content = cands[0].get("content") or {"role": "model", "parts": []}
        self.contents.append(content)
        turn = Turn(raw=data)
        texts = []
        for i, p in enumerate(content.get("parts") or []):
            if "text" in p and not p.get("thought"):
                texts.append(p["text"])
            if "functionCall" in p:
                fc = p["functionCall"]
                turn.calls.append(Call(fc.get("id") or f"call{i}", fc.get("name", ""), fc.get("args") or {}))
        turn.text = "".join(texts)
        return turn

    def send(self, text: str, files: list[Path] | None = None) -> Turn:
        parts = [{"text": text}]
        for f in files or []:
            parts.append({"inlineData": {"mimeType": "application/pdf", "data": base64.b64encode(f.read_bytes()).decode()}})
        self.contents.append({"role": "user", "parts": parts})
        return self._post()

    def results(self, outputs: list[tuple[Call, str]]) -> Turn:
        # ПРОВЕРИТЬ: роль хода с ответами функций (документированы только "user" и "model")
        self.contents.append({"role": "user", "parts": [
            {"functionResponse": {"name": c.name, "id": c.id, "response": {"result": out}}} for c, out in outputs]})
        return self._post()

    def state(self) -> dict:
        return {"contents": self.contents[-40:]}


PROVIDERS = {"openai": OpenAIProvider, "gemini": GeminiProvider}
