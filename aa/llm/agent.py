"""Агент для моделей кроме Claude (ЭКСПЕРИМЕНТАЛЬНО): цикл «модель ↔ инструменты», который у Claude делает Claude Code.

Наборы инструментов по тому, что просит вызывающий код (те же строки, что у Claude Code):
- "WebSearch": встроенный веб-поиск провайдера;
- "Read": файлы проекта; PDF из текста задания прикладывается к запросу целиком;
- "Read Grep Glob" и подобное (чат с ботом): read_file, list_dir, grep, только чтение и только внутри проекта;
- mcp_config + "mcp__browser__*": инструменты браузерного сервера (aa/llm/mcp_client.py) и вопрос владельцу
  (scripts/ask_owner.py) — для форм на сайтах.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from aa.core import ROOT
from aa.llm.providers import PROVIDERS, Call, ProviderError
from aa.llm.mcp_client import MCPClient
from aa import keys

MAX_STEPS = 60
MAX_OUT = 20000


def _inside(p: str) -> Path:
    path = (ROOT / p).resolve() if not Path(p).is_absolute() else Path(p).resolve()
    if ROOT.resolve() not in path.parents and path != ROOT.resolve():
        raise ValueError("путь вне папки проекта")
    if any(part in ("secrets", ".env") for part in path.relative_to(ROOT.resolve()).parts) or path.name == ".env":
        raise ValueError("секреты недоступны")
    return path


def read_file(path: str) -> str:
    p = _inside(path)
    if p.suffix.lower() == ".pdf":
        return "PDF приложен к заданию целиком, читай его там."
    return p.read_text(encoding="utf-8", errors="replace")[:MAX_OUT]


def list_dir(path: str = ".") -> str:
    p = _inside(path)
    return "\n".join(sorted(f"{x.name}/" if x.is_dir() else x.name for x in p.iterdir()))[:MAX_OUT]


def grep(pattern: str, path: str = ".") -> str:
    rx, out = re.compile(pattern, re.I), []
    base = _inside(path)
    for f in ([base] if base.is_file() else base.rglob("*")):
        if not f.is_file() or f.suffix in (".db", ".pdf", ".png", ".jpg", ".zip") or "secrets" in f.parts:
            continue
        try:
            for i, line in enumerate(f.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                if rx.search(line):
                    out.append(f"{f.relative_to(ROOT)}:{i}: {line[:200]}")
        except OSError:
            continue
        if len(out) > 200:
            break
    return "\n".join(out)[:MAX_OUT] or "нет совпадений"


def ask_owner(question: str) -> str:
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "ask_owner.py"), question], cwd=ROOT,
                       capture_output=True, text=True, timeout=700)
    return (r.stdout or r.stderr).strip()[:4000]


FILE_TOOLS = {
    "read_file": (read_file, "Прочитать текстовый файл проекта", {"path": {"type": "string"}}),
    "list_dir": (list_dir, "Список файлов в папке проекта", {"path": {"type": "string"}}),
    "grep": (grep, "Поиск строк по регулярному выражению в файлах проекта",
             {"pattern": {"type": "string"}, "path": {"type": "string"}}),
}


def _schema(props: dict, required: list | None = None) -> dict:
    return {"type": "object", "properties": props, "required": required if required is not None else list(props)}


def run(provider: str, model: str, prompt: str, tools: str | list | None = None, mcp_config: str | None = None,
        state: dict | None = None) -> tuple[str, dict]:
    """Выполнить задание. Возвращает (итоговый текст, состояние разговора для продолжения)."""
    spec = " ".join(tools) if isinstance(tools, list) else (tools or "")
    funcs: dict = {}
    decl: list = []
    files: list[Path] = []
    mcp = None
    browser = bool(mcp_config and "mcp__browser" in spec)
    if "Read" in spec or "Grep" in spec or "Glob" in spec or browser:   # браузер кладёт снимки страниц в файлы
        for name, (fn, desc, props) in FILE_TOOLS.items():
            funcs[name] = lambda a, fn=fn: fn(**a)
            decl.append({"name": name, "description": desc, "parameters": _schema(props, ["path"] if name != "grep" else ["pattern"])})
        files = [p for p in (Path(m) for m in re.findall(r"(/[^\s'\"]+\.pdf|[A-Za-z]:\\[^\s'\"]+\.pdf)", prompt)) if p.exists()][:3]
    if mcp_config and "mcp__browser" in spec:
        mcp = MCPClient.from_config(mcp_config, cwd=str(ROOT))
        for t in mcp.tools():
            funcs[t["name"]] = lambda a, n=t["name"]: mcp.call(n, a)
            decl.append({"name": t["name"], "description": t.get("description", "")[:1000],
                         "parameters": t.get("inputSchema") or _schema({})})
        if "ask_owner" in spec:
            funcs["ask_owner"] = lambda a: ask_owner(a.get("question", ""))
            decl.append({"name": "ask_owner", "description": "Задать владельцу вопрос в Telegram и дождаться ответа "
                         "(то же, что python scripts/ask_owner.py «вопрос»)", "parameters": _schema({"question": {"type": "string"}})})
    cls = PROVIDERS[provider]
    kw = {"previous_id": (state or {}).get("previous_id")} if provider == "openai" else {"contents": (state or {}).get("contents")}
    llm = cls(model, key=keys.get(provider), tools=decl, web_search="WebSearch" in spec, **kw)
    try:
        turn = llm.send(prompt, files)
        for _ in range(MAX_STEPS):
            if not turn.calls:
                return turn.text, llm.state()
            outs = []
            for c in turn.calls:
                outs.append((c, _call(funcs, c)))
            turn = llm.results(outs)
        raise ProviderError(f"агент не закончил за {MAX_STEPS} шагов")
    finally:
        if mcp:
            mcp.close()


def _call(funcs: dict, c: Call) -> str:
    fn = funcs.get(c.name)
    if not fn:
        return f"ОШИБКА: нет инструмента {c.name}"
    try:
        out = fn(c.args)
    except Exception as e:  # noqa: BLE001 — ошибка инструмента уходит модели в ответе
        return f"ОШИБКА: {type(e).__name__}: {e}"
    return (out if isinstance(out, str) else json.dumps(out, ensure_ascii=False))[:MAX_OUT]
