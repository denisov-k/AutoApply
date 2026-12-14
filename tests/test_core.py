"""Общее: конфиг и оверлей профиля, страны, обрезка текста, журналы."""
import json
import re
import os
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


class KvKeys(unittest.TestCase):
    """Каждый ключ kv в коде объявлен в aa/state.py (имя или префикс до «:»)."""

    def test_all_keys_declared(self):
        import ast
        from aa import state
        from aa.core import ROOT
        bad = []
        files = list((ROOT / "aa").rglob("*.py")) + list((ROOT / "scripts").glob("*.py"))
        for p in files:
            tree = ast.parse(p.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                literal = None
                if isinstance(node, ast.Call) and (getattr(node.func, "id", None) or getattr(node.func, "attr", None)) in ("kv_get", "kv_set"):
                    literal = node.args[1] if len(node.args) > 1 else None
                elif isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id in ("key", "session_key") for t in node.targets):
                    literal = node.value   # key = f"tg_kind:{...}" и т.п., потом kv_get(con, key)
                if isinstance(literal, ast.Constant) and isinstance(literal.value, str):
                    k = literal.value
                elif isinstance(literal, ast.JoinedStr) and literal.values and isinstance(literal.values[0], ast.Constant):
                    k = literal.values[0].value
                else:
                    continue
                if (":" in k or isinstance(literal, ast.Constant)) and not state.known(k):
                    bad.append(f"{p.name}:{node.lineno} {k}")
        self.assertEqual(bad, [])

    def test_profile_keys_from_registry(self):
        from aa import profiles, state
        self.assertEqual(set(profiles.PROFILE_KV), {"alert_suggestions", "salary_countries", "profile_countries", "salary_asked", "co_pending"})
        self.assertTrue(all(k in state.KEYS for k in profiles.PROFILE_KV))


class Schema(TempEnv):
    def test_old_database_migrates_once(self):
        import sqlite3
        from unittest import mock
        old = self.tmp / "old.db"
        con = sqlite3.connect(old)   # база до нумерации миграций: без колонок profile, user_version = 0
        con.executescript("CREATE TABLE vacancies (id TEXT PRIMARY KEY, title TEXT, status TEXT);"
                          "CREATE TABLE chat_replies (chat_id INTEGER, message_id INTEGER, PRIMARY KEY (chat_id, message_id));")
        con.execute("INSERT INTO vacancies VALUES ('a:1', 'Dev', 'new')")
        con.commit()
        con.close()
        with mock.patch.object(core, "DB_PATH", old):
            con = core.db()
            cols = {r[1] for r in con.execute("PRAGMA table_info(vacancies)")}
            self.assertIn("profile", cols)
            self.assertIn("profile", {r[1] for r in con.execute("PRAGMA table_info(chat_replies)")})
            self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], core.MIGRATIONS[-1][0])
            self.assertEqual(con.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            self.assertEqual(con.execute("SELECT title FROM vacancies").fetchone()[0], "Dev")   # данные на месте
            self.assertEqual(core.migrate(con), core.MIGRATIONS[-1][0])                         # повторно — без ошибок
            con.execute("SELECT * FROM mail_replies").fetchall()                                # таблицы всех модулей есть
            con.execute("SELECT * FROM vacancy_eval").fetchall()
            con.close()


class NoSilentExcept(unittest.TestCase):
    """Каждый except Exception оставляет след (журнал, сводка, сообщение, raise) или поясняет на своей строке, почему
    молчание нормально: тихие сбои однажды уже копились две недели незамеченными."""

    def test_every_broad_except_leaves_trace(self):
        import ast
        from aa.core import ROOT
        trace = ("log.", "logging.", "errors.append", "telegram.", "raise", "log_incident", "print(")
        bad = []
        for p in (ROOT / "aa").rglob("*.py"):
            src = p.read_text(encoding="utf-8")
            lines = src.splitlines()
            for node in ast.walk(ast.parse(src)):
                if not isinstance(node, ast.ExceptHandler) or (node.type and "Exception" not in ast.unparse(node.type)):
                    continue
                body = "\n".join(lines[node.body[0].lineno - 1:node.body[-1].end_lineno])
                head = lines[node.lineno - 1]
                why = head.split("#", 1)[1].replace("noqa: BLE001", "").strip(" —-:") if "#" in head else ""
                if not why and not any(t in body for t in trace):
                    bad.append(f"{p.relative_to(ROOT)}:{node.lineno}")
        self.assertEqual(bad, [])


class Prompts(TempEnv):
    def test_every_used_prompt_exists_and_override_wins(self):
        from aa import prompts
        from aa.core import ROOT
        used = set()
        for p in (ROOT / "aa").rglob("*.py"):
            used |= set(re.findall(r'prompts\.load\("(\w+)"\)', p.read_text(encoding="utf-8")))
        self.assertGreater(len(used), 10)
        self.assertEqual(sorted(n for n in used if not (ROOT / "prompts" / f"{n}.md").exists()), [])
        own = self.tmp / "profile" / "prompts"
        own.mkdir()
        (own / "score.md").write_text("свой текст", encoding="utf-8")
        with mock.patch.object(prompts, "PROFILE", self.tmp / "profile"):
            self.assertEqual(prompts.load("score"), "свой текст")             # свой вариант профиля
            self.assertNotEqual(prompts.load("triage"), "")                     # остальные из репозитория


class Redact(unittest.TestCase):
    def test_keys_in_urls_and_env_values_hidden(self):
        from aa.core import redact
        url = "503 for url 'https://api.adzuna.com/v1/api/jobs/de/search/1?app_id=0a1b2c3d&app_key=deadbeef00112233&what=Python'"
        out = redact(url)
        self.assertNotIn("deadbeef00112233", out)
        self.assertNotIn("0a1b2c3d", out)
        self.assertIn("what=Python", out)
        self.assertEqual(redact("?page=2&id=5"), "?page=2&id=5")
        self.assertEqual(redact("https://api.telegram.org/bot123:AAH-x_y/sendMessage"), "https://api.telegram.org/bot***/sendMessage")
        with mock.patch.dict(os.environ, {"SOME_API_KEY": "s3cr3t-value-123"}):
            self.assertEqual(redact("ключ s3cr3t-value-123 в тексте"), "ключ *** в тексте")

    def test_telegram_send_redacts(self):
        from aa import telegram
        with mock.patch.dict(os.environ, {"TG_CHAT_ID": "1"}), mock.patch.object(telegram, "api", return_value={"message_id": 7}) as api:
            telegram.send("ошибка ?app_key=abcdef123456")
        self.assertIn("app_key=***", api.call_args.kwargs["text"])
