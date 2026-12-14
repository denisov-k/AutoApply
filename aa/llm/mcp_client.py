"""Минимальный клиент MCP по stdio: запускает сервер из конфигурации (как у Claude Code: {"mcpServers": {...}}),
отдаёт список его инструментов и вызывает их. Нужен, чтобы формы на сайтах заполняли и другие модели (aa/llm/agent.py)
через тот же браузерный сервер Playwright MCP.
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
from pathlib import Path


class MCPError(RuntimeError):
    pass


class MCPClient:
    def __init__(self, command: str, args: list[str], env: dict | None = None, cwd: str | None = None, timeout: int = 120):
        self.proc = subprocess.Popen([command, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, text=True, encoding="utf-8", cwd=cwd,
                                     env={**os.environ, **(env or {})})
        self.timeout, self._id, self._lock = timeout, 0, threading.Lock()
        self._inbox: queue.Queue = queue.Queue()
        threading.Thread(target=self._reader, daemon=True).start()
        self._request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "autoapply", "version": "1"}})
        self._notify("notifications/initialized")

    @classmethod
    def from_config(cls, path: str | Path, server: str = "browser", cwd: str | None = None) -> "MCPClient":
        cfg = json.loads(Path(path).read_text(encoding="utf-8"))["mcpServers"][server]
        return cls(cfg["command"], cfg.get("args") or [], cfg.get("env"), cwd)

    def _send(self, msg: dict) -> None:
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def _notify(self, method: str, params: dict | None = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, **({"params": params} if params else {})})

    def _reader(self) -> None:
        """Один поток читает все сообщения сервера в очередь (ответы и уведомления)."""
        for line in self.proc.stdout:
            try:
                self._inbox.put(json.loads(line))
            except ValueError:
                continue
        self._inbox.put(None)   # сервер закрылся

    def _request(self, method: str, params: dict) -> dict:
        with self._lock:
            self._id += 1
            rid = self._id
            self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
            deadline = time.time() + self.timeout
            while True:
                left = deadline - time.time()
                if left <= 0:
                    raise MCPError(f"{method}: нет ответа за {self.timeout} с")
                try:
                    msg = self._inbox.get(timeout=left)
                except queue.Empty:
                    continue
                if msg is None:
                    raise MCPError(f"{method}: сервер закрылся")
                if msg.get("id") != rid:
                    continue   # уведомления и ответы на старые запросы пропускаем
                if "error" in msg:
                    raise MCPError(f"{method}: {msg['error']}")
                return msg.get("result") or {}

    def tools(self) -> list[dict]:
        """[{"name", "description", "inputSchema"}]"""
        return self._request("tools/list", {}).get("tools") or []

    def call(self, name: str, args: dict) -> str:
        res = self._request("tools/call", {"name": name, "arguments": args or {}})
        parts = []
        for c in res.get("content") or []:
            if c.get("type") == "text":
                parts.append(c.get("text", ""))
            elif c.get("type") == "image":
                parts.append("[картинка опущена]")
        text = "\n".join(parts)
        return ("ОШИБКА: " + text) if res.get("isError") else text

    def close(self) -> None:
        try:
            self.proc.stdin.close()
            self.proc.terminate()
            self.proc.wait(timeout=10)
        except Exception:  # noqa: BLE001 — процесс завис или уже закрыт: добиваем
            self.proc.kill()
