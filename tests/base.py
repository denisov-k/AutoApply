"""Общее для тестов: временная база и папки, подмена сети ответами из tests/fixtures/.

Тесты не ходят в сеть, не трогают db/, profile/ и config.toml проекта. Запуск: python -m unittest discover -s tests
"""
from __future__ import annotations

import shutil
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

from aa import core  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def example_config() -> dict:
    with open(ROOT / "config.example.toml", "rb") as f:
        return tomllib.load(f)


class FakeHTTP:
    """Подмена httpx.Client: ответы по подстроке адреса. routes = {подстрока: (код, тело)}."""

    def __init__(self, routes: dict[str, tuple[int, bytes]]):
        self.routes, self.seen = routes, []

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.seen.append(url)
        for key, (status, body) in self.routes.items():
            if key in url:
                return httpx.Response(status, content=body)
        return httpx.Response(404, content=b"{}")

    def client_class(self):
        fake = self
        real = httpx.Client

        class Client(real):
            def __init__(self, *a, **kw):
                kw.pop("transport", None)
                super().__init__(*a, transport=httpx.MockTransport(fake.handler), **kw)
        return Client

    def patch(self):
        return mock.patch.object(httpx, "Client", self.client_class())


class TempEnv(unittest.TestCase):
    """Временная база и папка профиля на время теста."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "profile").mkdir()
        self._patches = [mock.patch.object(core, "DB_PATH", self.tmp / "jobs.db")]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)
