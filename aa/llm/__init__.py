"""Один клиент языковой модели для всего проекта.

Провайдер по умолчанию: Claude Code CLI (`claude -p`), вход по подписке. Экспериментально: OpenAI и Gemini через
их API (aa/llm/providers.py, aa/llm/agent.py), выбор в боте («Настройка» → «ИИ») или [llm] provider в config.toml. Все вызовы идут через run(): оценка вакансий
и письма (aa/scoring/brain.py), формы на сайтах (aa/apply/webforms.py), чат с ботом (aa/bot/commands.py), поиск каналов и компаний
(scripts/). Здесь же журнал последних запросов и ответов (work/last_prompt_<tag>.txt, last_answer_<tag>.txt) и
предупреждения владельцу, если слетел вход или кончились лимиты. Другой провайдер добавляется здесь же.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from aa.core import ROOT, WORK_DIR
from aa.i18n import tr
from aa import telegram
from aa import keys

log = logging.getLogger("aa.llm")
_AUTH_RE = re.compile(r"/login|log ?in|logged out|not authenticated|authenticat|unauthori[sz]ed|\b401\b|invalid api key|oauth|token.{0,20}expired", re.I)
_LIMIT_RE = re.compile(r"usage limit|rate limit|limit reached|quota|\b429\b|out of (credits|usage)", re.I)


class LLMError(RuntimeError):
    pass


@dataclass
class Result:
    ok: bool
    text: str = ""
    error: str = ""
    cost: float | None = None
    raw: dict = field(default_factory=dict)


def exe() -> str | None:
    return (os.environ.get("AA_CLAUDE_EXE") or shutil.which("claude") or shutil.which("claude.cmd")
            or next((str(p) for p in (Path(os.environ.get("APPDATA", "")) / "npm" / "claude.cmd",
                                      Path.home() / ".local" / "bin" / "claude", Path("/usr/bin/claude"))
                     if p.exists()), None))


def health(failed: bool, text: str) -> None:
    """Слетел вход в Claude или кончились лимиты → предупреждение владельцу в бот."""
    try:
        if not failed:
            telegram.alert_clear("claude_login")
            telegram.alert_clear("claude_limit")
        elif _AUTH_RE.search(text):
            telegram.alert_once("claude_login", tr("🔑 <b>Слетел вход в Claude на сервере</b>. Оценка вакансий, письма и ответы HR остановлены. Нужно войти заново: claude → /login в терминале сервера."))
        elif _LIMIT_RE.search(text):
            telegram.alert_once("claude_limit", tr("⏳ <b>Кончились лимиты Claude</b>. Прогоны продолжатся, когда лимиты обновятся. Если повторяется, можно перевести оценку вакансий на Sonnet."), hours=12)
    except Exception:  # noqa: BLE001
        log.exception("claude health alert")


PROVIDER_NAMES = {"claude": "Claude", "openai": "OpenAI", "gemini": "Gemini"}
DEFAULT_MODELS = {   # по документации на 12.2026; переопределяются в [llm] config.toml
    "openai": {"main": "gpt-6.2-sol", "fast": "gpt-6-luna"},
    "gemini": {"main": "gemini-4-hydrogen", "fast": "gemini-3.5-flash-lite"},
}
FAST_ALIASES = {"haiku"}


def _kv(key: str, value: str | None = None) -> str:
    """Чтение или запись kv; без базы (скрипты, тесты) молча ничего."""
    try:
        from aa.core import db, kv_get, kv_set
        if value is None:
            return kv_get(db(), key, "") or ""
        kv_set(db(), key, value)
    except Exception:  # noqa: BLE001 — без базы (скрипты, тесты): без сохранения
        pass
    return value or ""


def provider() -> str:
    """Активный провайдер: выбор в боте (kv llm_provider) > [llm] provider в config.toml > claude."""
    try:
        from aa.core import db, kv_get, load_config
        p = kv_get(db(), "llm_provider", "") or load_config().get("llm", {}).get("provider", "")
    except Exception:  # noqa: BLE001 — нет базы или конфига: Claude по умолчанию
        p = ""
    return p if p in PROVIDER_NAMES else "claude"


def _model_for(prov: str, model: str | None) -> str:
    from aa.core import load_config
    cfg = load_config().get("llm", {})
    kind = "fast" if (model or "").lower() in FAST_ALIASES else "main"
    if model and model.lower() not in FAST_ALIASES and not model.lower().startswith(("claude", "sonnet", "opus")):
        return model   # явное имя модели этого провайдера
    return cfg.get(f"{prov}_{kind}_model") or DEFAULT_MODELS[prov][kind]


def _run_other(prov: str, prompt: str, tag: str, tools, mcp_config, model, cont, check) -> "Result":
    """OpenAI или Gemini через aa/llm/agent.py (ЭКСПЕРИМЕНТАЛЬНО)."""
    from aa.llm import agent
    from aa.llm.providers import ProviderError
    if not keys.get(prov):
        keys.remind(prov)
        err = f"{PROVIDER_NAMES[prov]}: нет ключа API (бот попросит его в Telegram)"
        if check:
            raise LLMError(err)
        return Result(False, error=err)
    state_file = WORK_DIR / f"chat_state_{prov}.json"
    state = json.loads(state_file.read_text(encoding="utf-8")) if cont and state_file.exists() else None
    (WORK_DIR / f"last_prompt_{tag}.txt").write_text(prompt, encoding="utf-8")
    try:
        text, new_state = agent.run(prov, _model_for(prov, model), prompt, tools, mcp_config, state)
    except Exception as e:  # noqa: BLE001
        err = f"{PROVIDER_NAMES[prov]}: {type(e).__name__}: {str(e)[:400]}"
        if isinstance(e, ProviderError) and (" 401" in str(e) or " 403" in str(e)):
            try:
                telegram.alert_once(f"llm_key_{prov}", f"🔑 {PROVIDER_NAMES[prov]} не принимает ключ API. Новый ключ: /accounts")
            except Exception:  # noqa: BLE001 — предупреждение не главное: ошибка уже в результате
                pass
        (WORK_DIR / f"last_answer_{tag}.txt").write_text(err, encoding="utf-8")
        if check:
            raise LLMError(err) from e
        return Result(False, error=err)
    if cont or tag == "owner_chat":
        state_file.write_text(json.dumps(new_state, ensure_ascii=False), encoding="utf-8")
    (WORK_DIR / f"last_answer_{tag}.txt").write_text(text, encoding="utf-8")
    return Result(True, text=text)


def run(prompt: str, tag: str, *, timeout: int = 1200, tools: str | list[str] | None = None,
        mcp_config: str | None = None, model: str | None = None, cont: bool = False, cwd: Path | None = None,
        env: dict | None = None, check: bool = True, health_check: bool = True, system: str | None = None) -> Result:
    """Один вызов модели. tools: разрешённые инструменты; mcp_config: свои MCP-серверы (только они);
    cont: продолжить прошлый разговор в этой папке; check: бросить LLMError при неудаче.
    Провайдер: provider() — Claude (Claude Code CLI) или, экспериментально, OpenAI / Gemini (aa/llm/agent.py)."""
    prov = provider()
    if prov != "claude":
        return _run_other(prov, (system + "\n\n" + prompt) if system else prompt, tag, tools, mcp_config, model, cont, check)
    path = exe()
    if not path:
        if check:
            raise LLMError("claude CLI не найден в PATH")
        return Result(False, error=tr("claude CLI не найден в PATH"))
    cmd = [path, "-p", "--output-format", "json"]
    session_key = f"llm_session:{tag}"
    if cont:
        # продолжаем СВОЙ разговор по номеру сессии: --continue взял бы последний разговор в папке проекта,
        # а это обычно автоматический вызов бота (оценка, разбор названий), и вопрос владельца попал бы в чужой контекст
        sid = _kv(session_key)
        if sid:
            cmd += ["--resume", sid]
    if mcp_config:
        cmd += ["--mcp-config", mcp_config, "--strict-mcp-config"]
    if tools:
        cmd += ["--allowedTools", *(tools.split() if isinstance(tools, str) and " " in tools else
                                    [tools] if isinstance(tools, str) else tools)]
    if model:
        cmd += ["--model", model]
    if system:   # роль поверх правил проекта (например, чат владельца: не разработка, а поиск работы)
        cmd += ["--append-system-prompt", system]
    (WORK_DIR / f"last_prompt_{tag}.txt").write_text(prompt, encoding="utf-8")
    try:
        proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8", timeout=timeout,
                              cwd=cwd or ROOT, env={**os.environ, **(env or {})})
    except (subprocess.SubprocessError, OSError) as e:
        if check:
            raise LLMError(f"claude: {e}") from e
        return Result(False, error=str(e))
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        data = {}
    result = data.get("result", "") if isinstance(data, dict) else ""
    failed = proc.returncode != 0 or bool(isinstance(data, dict) and data.get("is_error"))
    if health_check:   # перевод интерфейса не трогает предупреждения: иначе сбой перевода переводил бы сам себя
        health(failed, f"{proc.stderr} {result if failed else ''}")
    (WORK_DIR / f"last_answer_{tag}.txt").write_text(result or proc.stderr or proc.stdout, encoding="utf-8")
    if failed:
        err = f"claude -p exit {proc.returncode}: {(proc.stderr or str(result))[:500]}"
        if check:
            raise LLMError(err)
        return Result(False, text=result, error=err, raw=data if isinstance(data, dict) else {})
    if isinstance(data, dict) and data.get("session_id") and (cont or tag == "owner_chat"):
        _kv(session_key, data["session_id"])   # следующий cont продолжит именно этот разговор
    return Result(True, text=result or proc.stdout, cost=data.get("total_cost_usd") if isinstance(data, dict) else None,
                  raw=data if isinstance(data, dict) else {})


def ask(prompt: str, tag: str, timeout: int = 1200, tools: str = "") -> str:
    """Задача модели с ответом текстом; при неудаче LLMError."""
    r = run(prompt, tag, timeout=timeout, tools=tools or None, check=False)
    if not r.ok:
        raise LLMError(r.error)
    return r.text


# ---------------------------------------------------------------- разбор JSON из ответа модели

def extract_json(text: str):
    """JSON из ответа модели (в ```json``` или посреди текста); строки очищены для людей (brain.humanize)."""
    from aa.texttools import humanize
    m = re.search(r"```(?:json)?\s*(.+?)```", text, flags=re.S)
    if m:
        text = m.group(1)
    start = min([i for i in (text.find("["), text.find("{")) if i >= 0], default=-1)
    end = max(text.rfind("]"), text.rfind("}"))
    if start < 0 or end < 0:
        raise LLMError("в ответе нет JSON")
    raw = text[start:end + 1]
    try:
        return humanize(json.loads(raw))
    except json.JSONDecodeError:
        return humanize(json.loads(_balance(raw)))   # модель изредка ставит лишнюю или не ту закрывающую скобку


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
