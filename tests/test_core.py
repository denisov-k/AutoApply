"""Общее: конфиг и оверлей профиля, страны, обрезка текста, журналы."""
import json
import re
import unittest
from unittest import mock

from base import TempEnv

from aa import core
from aa import texttools
class ConfigOverlay(TempEnv):
    def test_search_toml_over_config(self):
        root = self.tmp
        (root / "config.toml").write_bytes((core.ROOT / "config.example.toml").read_bytes())
        (root / "profile" / "search.toml").write_text('[filters]\ntitle_include = "farm"\n[hh]\nqueries = []\n', encoding="utf-8")
        with mock.patch.object(core, "ROOT", root), mock.patch.object(core, "PROFILE", root / "profile"):
            cfg = core.load_config()
        self.assertEqual(cfg["filters"]["title_include"], "farm")
        self.assertEqual(cfg["hh"]["queries"], [])
        self.assertIn("title_exclude", cfg["filters"])   # остальное из config.toml на месте
        from aa.scoring import salary
        self.assertEqual(salary.fx_rates(cfg)["RUB"], 1)   # свежие курсы поверх конфига


class Geo(TempEnv):
    def test_countries_in(self):
        from aa import geo
        self.assertEqual(geo.countries_in("Venlo, Netherlands"), {"NL"})
        self.assertEqual(geo.countries_in("Den Haag / Westland, Nederland"), {"NL"})
        self.assertEqual(geo.countries_in("Columbus, OH"), {"US"})
        self.assertEqual(geo.countries_in("Newark, New Jersey"), {"US"})        # не остров Джерси
        self.assertEqual(geo.countries_in("San Jose, CA"), {"US", "CA"})        # двузначный код: оба варианта
        self.assertEqual(geo.countries_in("Rotterdam"), set())                  # страны нет: не отсекаем

    def test_location_ok(self):
        from aa import geo
        self.assertTrue(geo.location_ok("Rotterdam", False, ["NL"]))
        self.assertTrue(geo.location_ok("Paris, France; Amsterdam, Netherlands", False, ["NL"]))
        self.assertFalse(geo.location_ok("Thessaloniki, Greece", False, ["NL"]))
        self.assertTrue(geo.location_ok("Thessaloniki, Greece", True, ["NL"]))  # удалённая
        self.assertTrue(geo.location_ok("Columbus, OH", False, []))             # фильтр выключен
        self.assertEqual(geo.targets({"filters": {}}), [])

    def test_alert_suggestions_of_all_profiles(self):
        from aa.replies import inbox
        con = core.db()
        core.kv_set(con, "profile_kv:грядки NL", json.dumps({"alert_suggestions": json.dumps([{"url": "https://www.youngcapital.nl/x"}])}))
        self.assertEqual(inbox._alert_domain(con, "mail.youngcapital.nl"), "suggested")
        self.assertEqual(inbox._alert_domain(con, "example.org"), "")


class Clip(TempEnv):
    def test_word_boundary(self):
        self.assertEqual(texttools.clip("Форма не отправлена, ждём ответ", 18), "Форма не…")
        self.assertEqual(texttools.clip("коротко", 50), "коротко")


class NoTokenInLogs(TempEnv):
    def test_httpx_quiet(self):
        import logging
        self.assertGreaterEqual(logging.getLogger("httpx").level, logging.WARNING)   # адреса с токеном бота не в журнал


class VacancyStatuses(unittest.TestCase):
    """Каждый статус вакансии в коде (set_status и SQL по таблице vacancies) есть в core.STATUSES: опечатка в строке
    иначе ничем не ловится."""

    def test_all_literals_known(self):
        import ast
        from pathlib import Path
        from aa.core import ROOT, STATUSES
        bad = []
        for p in (ROOT / "aa").rglob("*.py"):
            tree = ast.parse(p.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == "set_status" \
                        and len(node.args) >= 3 and isinstance(node.args[2], ast.Constant):
                    if node.args[2].value not in STATUSES:
                        bad.append(f"{p.name}:{node.lineno} set_status {node.args[2].value}")
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and "vacancies" in node.value \
                        and not re.search(r"chat_replies|mail_replies|vacancy_eval", node.value):
                    sql = node.value
                    vals = re.findall(r"\bstatus\s*(?:=|<>|!=)\s*'(\w+)'", sql)
                    for grp in re.findall(r"\bstatus\s+(?:NOT\s+)?IN\s*\(([^)]*)\)", sql):
                        vals += re.findall(r"'(\w+)'", grp)
                    bad += [f"{p.name}:{node.lineno} SQL {v}" for v in vals if v not in STATUSES]
        self.assertEqual(bad, [])

    def test_set_status_rejects_unknown(self):
        from aa import core
        with self.assertRaises(ValueError):
            core.set_status(None, "x", "tg_sent")
