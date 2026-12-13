"""Клиент модели и разбор её ответов."""
import json
from unittest import mock

from base import TempEnv

from aa import core, llm
import sys
from pathlib import Path
import httpx
from aa.llm import agent, providers


def resp(body: dict) -> bytes:
    return json.dumps(body).encode()


class OpenAIAdapter(TempEnv):
    def test_function_call_loop(self):
        bodies = []
        replies = [
            {"id": "r1", "output": [{"type": "function_call", "call_id": "c1", "name": "read_file",
                                     "arguments": "{\"path\": \"README.md\"}"}]},
            {"id": "r2", "output": [{"type": "message", "content": [{"type": "output_text", "text": "готово"}]}]},
        ]

        def handler(request):
            bodies.append(json.loads(request.content))
            assert request.headers["Authorization"] == "Bearer k"
            return httpx.Response(200, content=resp(replies[len(bodies) - 1]))
        with mock.patch.object(httpx, "post", lambda url, json, timeout, headers: handler(
                httpx.Request("POST", url, json=json, headers=headers))):
            p = providers.OpenAIProvider("gpt-x", key="k", tools=[{"name": "read_file", "parameters": {"type": "object"}}],
                                         web_search=True)
            t = p.send("привет")
            self.assertEqual(t.calls[0].name, "read_file")
            self.assertEqual(t.calls[0].args, {"path": "README.md"})
            t2 = p.results([(t.calls[0], "содержимое")])
        self.assertEqual(t2.text, "готово")
        self.assertIn({"type": "web_search"}, bodies[0]["tools"])
        self.assertEqual(bodies[1]["previous_response_id"], "r1")
        self.assertEqual(bodies[1]["input"][0], {"type": "function_call_output", "call_id": "c1", "output": "содержимое"})


class GeminiAdapter(TempEnv):
    def test_function_call_loop(self):
        bodies = []
        replies = [
            {"candidates": [{"content": {"role": "model", "parts": [{"functionCall": {"name": "grep", "args": {"pattern": "x"}}}]}}]},
            {"candidates": [{"content": {"role": "model", "parts": [{"text": "ок"}]}}]},
        ]

        def post(url, json, timeout, headers):
            import copy
            bodies.append(copy.deepcopy(json))   # адаптер дополняет список сообщений после ответа
            assert headers["x-goog-api-key"] == "g" and "gem-x:generateContent" in url
            return httpx.Response(200, content=resp(replies[len(bodies) - 1]), request=httpx.Request("POST", url))
        with mock.patch.object(httpx, "post", post):
            p = providers.GeminiProvider("gem-x", key="g", tools=[{"name": "grep", "parameters": {"type": "object"}}])
            t = p.send("найди", files=[])
            t2 = p.results([(t.calls[0], "нет совпадений")])
        self.assertEqual(t2.text, "ок")
        fr = bodies[1]["contents"][-1]["parts"][0]["functionResponse"]
        self.assertEqual((fr["name"], fr["response"]), ("grep", {"result": "нет совпадений"}))
        self.assertEqual(len(bodies[1]["contents"]), 3)          # вопрос, ответ модели, ответ функции

    def test_error_status(self):
        with mock.patch.object(httpx, "post", lambda *a, **kw: httpx.Response(401, content=b"bad key")):
            with self.assertRaisesRegex(providers.ProviderError, "401"):
                providers.GeminiProvider("m", key="g").send("x")


class Agent(TempEnv):
    def test_tools_and_pdf(self):
        pdf = self.tmp / "cv.pdf"
        pdf.write_bytes(b"%PDF-1.4 test")
        seen = {}

        class Fake:
            def __init__(self, model, key=None, tools=None, web_search=False, **kw):
                seen.update(model=model, tools=[t["name"] for t in tools], web=web_search)
                self.n = 0

            def send(self, text, files=None):
                seen["files"] = files
                return providers.Turn(calls=[providers.Call("1", "list_dir", {"path": "."})])

            def results(self, outs):
                seen["out"] = outs[0][1]
                return providers.Turn(text="итог")

            def state(self):
                return {"previous_id": "x"}
        with mock.patch.dict(providers.PROVIDERS, {"openai": Fake}), mock.patch.dict(agent.PROVIDERS, {"openai": Fake}), \
                mock.patch("aa.keys.get", return_value="k"):
            text, st = agent.run("openai", "m", f"Прочитай резюме {pdf}", "Read")
        self.assertEqual(text, "итог")
        self.assertEqual(seen["files"], [pdf])
        self.assertIn("read_file", seen["tools"])
        self.assertIn("README.md", seen["out"])                  # list_dir корня проекта

    def test_no_secrets(self):
        with self.assertRaises(ValueError):
            agent.read_file("secrets/hh/config.json")
        with self.assertRaises(ValueError):
            agent.read_file("../../etc/passwd")


class MCP(TempEnv):
    def test_client_with_fake_server(self):
        from aa.llm.mcp_client import MCPClient
        c = MCPClient(sys.executable, [str(Path(__file__).with_name("fake_mcp_server.py"))], timeout=20)
        try:
            self.assertEqual([t["name"] for t in c.tools()], ["echo"])
            self.assertEqual(c.call("echo", {"text": "привет"}), "эхо: привет")   # уведомление перед ответом пропущено
        finally:
            c.close()


class Switch(TempEnv):
    def test_provider_choice_and_missing_key(self):
        con = core.db()
        self.assertEqual(llm.provider(), "claude")
        core.kv_set(con, "llm_provider", "gemini")
        self.assertEqual(llm.provider(), "gemini")
        with mock.patch("aa.keys.get", return_value=None), mock.patch("aa.keys.remind") as remind, \
                mock.patch.object(llm, "WORK_DIR", self.tmp):
            r = llm.run("x", "t", check=False)
        self.assertFalse(r.ok)
        self.assertIn("ключа", r.error)
        remind.assert_called_once_with("gemini")

    def test_models_and_routing(self):
        with mock.patch("aa.core.load_config", return_value={"llm": {"gemini_fast_model": "flash-x"}}):
            self.assertEqual(llm._model_for("gemini", "haiku"), "flash-x")
            self.assertEqual(llm._model_for("gemini", "sonnet"), llm.DEFAULT_MODELS["gemini"]["main"])
            self.assertEqual(llm._model_for("openai", None), llm.DEFAULT_MODELS["openai"]["main"])
        core.kv_set(core.db(), "llm_provider", "openai")
        with mock.patch("aa.keys.get", return_value="k"), mock.patch.object(llm, "WORK_DIR", self.tmp), \
                mock.patch("aa.core.load_config", return_value={}), \
                mock.patch.object(agent, "run", return_value=("ответ", {"previous_id": "r"})) as run:
            r = llm.run("вопрос", "owner_chat", tools=["Read", "Grep"], model="haiku")
        self.assertTrue(r.ok)
        self.assertEqual(r.text, "ответ")
        self.assertEqual(run.call_args[0][1], llm.DEFAULT_MODELS["openai"]["fast"])
        self.assertTrue((self.tmp / "chat_state_openai.json").exists())   # разговор с владельцем продолжится


class LLM(TempEnv):
    def test_command_and_result(self):
        from aa import llm
        import subprocess as sp
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return sp.CompletedProcess(cmd, 0, stdout=json.dumps({"result": "ок", "total_cost_usd": 0.01}), stderr="")
        with mock.patch.object(llm, "exe", return_value="claude"), mock.patch.object(llm.subprocess, "run", fake_run), \
                mock.patch.object(llm, "health"), mock.patch.object(llm, "WORK_DIR", self.tmp):
            r = llm.run("привет", "t", tools="Read Grep", cont=True, mcp_config="m.json", model="sonnet")
        self.assertTrue(r.ok)
        self.assertEqual((r.text, r.cost), ("ок", 0.01))
        cmd = calls[0]
        self.assertNotIn("--continue", cmd)        # свой разговор продолжается через --resume (OwnerChatSession)
        self.assertEqual(cmd[cmd.index("--allowedTools") + 1:cmd.index("--allowedTools") + 3], ["Read", "Grep"])
        self.assertIn("--strict-mcp-config", cmd)

    def test_failure(self):
        from aa import llm
        import subprocess as sp
        fail = lambda cmd, **kw: sp.CompletedProcess(cmd, 1, stdout="", stderr="usage limit reached")   # noqa: E731
        with mock.patch.object(llm, "exe", return_value="claude"), mock.patch.object(llm.subprocess, "run", fail), \
                mock.patch.object(llm, "health") as health, mock.patch.object(llm, "WORK_DIR", self.tmp):
            r = llm.run("x", "t", check=False)
            self.assertFalse(r.ok)
            health.assert_called_once()
            with self.assertRaises(llm.LLMError):
                llm.run("x", "t")


class ExtractJson(TempEnv):
    def test_variants(self):
        self.assertEqual(llm.extract_json('```json\n[{"a": 1}]\n```'), [{"a": 1}])
        self.assertEqual(llm.extract_json('Вот ответ: {"x": "y"} готово'), {"x": "y"})
        self.assertEqual(llm.extract_json('[{"a": "x } y"}\n}\n]'), [{"a": "x } y"}])   # лишняя скобка от модели


class OwnerChatSession(TempEnv):
    def test_resume_own_session(self):
        from aa import llm
        import subprocess as sp
        calls = []

        def fake(cmd, **kw):
            calls.append(cmd)
            return sp.CompletedProcess(cmd, 0, stdout=json.dumps({"result": "ок", "session_id": f"s{len(calls)}"}), stderr="")
        with mock.patch.object(llm, "exe", return_value="claude"), mock.patch.object(llm.subprocess, "run", fake), \
                mock.patch.object(llm, "health"), mock.patch.object(llm, "WORK_DIR", self.tmp), \
                mock.patch.object(llm, "provider", return_value="claude"):
            llm.run("первый вопрос", "owner_chat", cont=False)        # новый разговор владельца
            llm.run("разбор названий", "triage0")                     # автоматический вызов бота
            llm.run("второй вопрос", "owner_chat", cont=True)
        self.assertNotIn("--continue", calls[2])
        self.assertEqual(calls[2][calls[2].index("--resume") + 1], "s1")   # свой разговор, а не разбор названий
        self.assertNotIn("--resume", calls[1])
