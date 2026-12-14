"""Маршрутизация бота: команды, ожидания ответа (секреты, ответы в формы), задачи для Claude, кнопки."""
import unittest
from unittest import mock

from base import TempEnv

from aa import core
from aa.bot import ai_chat as bot_ai_chat, commands as bot_cmd, queue as bot_queue
from aa import telegram
from aa.bot import router as bot_router


def msg(text="", **kw):
    return {"text": text, "chat": {"id": 1}, "message_id": 10, **kw}


class Router(TempEnv):
    def setUp(self):
        super().setUp()
        self.sent, self.api = [], []
        self._patches += [mock.patch.object(telegram, "send", lambda t, b=None: self.sent.append(t)),
                          mock.patch.object(telegram, "api", lambda method, **kw: self.api.append(method) or {}),
                          mock.patch.object(bot_ai_chat, "start_claude", lambda t, new: self.sent.append(f"CLAUDE:{t}"))]
        for p in self._patches[-3:]:
            p.start()
        self.con = core.db()

    def test_longer_prefix_wins(self):
        names = [p for p, _ in bot_router.COMMANDS]
        self.assertLess(names.index("/profiles"), names.index("/profile"))
        with mock.patch("aa.bot.profile_wizard.start") as start:
            bot_router.handle_text(msg("/profile"))
        start.assert_called_once()

    def test_plain_text_goes_to_claude(self):
        bot_router.handle_text(msg("найди мне каналы"))
        self.assertEqual(self.sent, ["CLAUDE:найди мне каналы"])

    def test_secret_await_deletes_message_and_skips_forms(self):
        core.kv_set(self.con, "await_edit", "w:mail_pass")
        with mock.patch("aa.bot.setup_wizard.on_text") as on_text, mock.patch("aa.apply.owner.take_reply") as take:
            bot_router.handle_text(msg("app-password"))
        on_text.assert_called_once_with("mail_pass", "app-password")
        take.assert_not_called()                       # пароль не уходит в ответ на вопрос из формы
        self.assertIn("deleteMessage", self.api)
        self.assertEqual(core.kv_get(self.con, "await_edit"), "")

    def test_non_secret_await(self):
        core.kv_set(self.con, "await_edit", "s:")
        with mock.patch("aa.scoring.salary_dialog.on_text", return_value="ok") as on_text, mock.patch("aa.apply.owner.take_reply", return_value=None):
            bot_router.handle_text(msg("300000"))
        on_text.assert_called_once()
        self.assertNotIn("deleteMessage", self.api)

    def test_unknown_await_is_reset(self):
        core.kv_set(self.con, "await_edit", "zz:1")
        with mock.patch("aa.apply.owner.take_reply", return_value=None):
            bot_router.handle_text(msg("привет"))
        self.assertEqual(core.kv_get(self.con, "await_edit"), "")
        self.assertEqual(self.sent, ["CLAUDE:привет"])

    def test_document_only_when_waiting_resume(self):
        bot_router.handle_text(msg(document={"file_id": "x", "file_name": "cv.pdf"}))
        self.assertIn("/facts", self.sent[-1])

    def test_cookies_file_goes_to_site_import(self):
        core.kv_set(core.db(), "await_edit", "w:cookies_habr")
        with mock.patch("aa.bot.site_accounts.on_cookies") as on_cookies:
            bot_router.handle_text(msg(document={"file_id": "x", "file_name": "cookies.txt"}))
        on_cookies.assert_called_once()
        self.assertEqual(on_cookies.call_args[0][1], "habr")

    def test_callback_dispatch(self):
        with mock.patch("aa.bot.setup_wizard.on_button", return_value="готово") as on_button:
            bot_router.handle_callback({"id": "1", "data": "w:prs:основной", "message": {"chat": {"id": 1}, "message_id": 5}})
        on_button.assert_called_once_with("prs", "основной")
        self.assertIn("answerCallbackQuery", self.api)


class Language(TempEnv):
    def setUp(self):
        super().setUp()
        from aa import i18n
        self.i18n = i18n
        for p in (mock.patch.object(i18n, "LOCAL_DIR", self.tmp / "loc"), mock.patch.object(i18n, "REPO_DIR", self.tmp / "repo"),
                  mock.patch.dict(i18n._cache, clear=True)):
            p.start()
            self._patches.append(p)
        (self.tmp / "loc").mkdir()

    def catalog(self, data, code="en"):
        import json
        (self.tmp / "loc" / f"{code}.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def test_ru_and_catalog(self):
        tr = self.i18n.tr
        self.assertEqual(tr("Найдено {n} вакансий", n=5), "Найдено 5 вакансий")
        self.catalog({"Найдено {n} вакансий": "Found {n} jobs", "Сломано {n}": "Broken {m}"})
        self.i18n.set_lang("en")
        self.assertEqual(tr("Найдено {n} вакансий", n=5), "Found 5 jobs")
        self.assertEqual(tr("Нет в каталоге {n}", n=1), "Нет в каталоге 1")      # нет перевода: русский
        self.assertEqual(tr("Сломано {n}", n=2), "Сломано 2")                    # сломанный перевод: русский

    def test_placeholders_ok(self):
        ok = self.i18n.placeholders_ok
        self.assertTrue(ok("<b>Очередь</b> · {p0}: {p1:,}", "<b>Queue</b> · {p0}: {p1:,}"))
        self.assertFalse(ok("{p0} из {p1}", "{p0} of"))
        self.assertFalse(ok("<b>{p0}</b>", "{p0}"))

    def test_msgids_from_code(self):
        ids = self.i18n.msgids()
        self.assertIn("✅ Язык интерфейса: {p0}", ids)
        self.assertIn("Все", ids)                    # N_ у констант модуля тоже в каталоге
        self.assertGreater(len(ids), 300)

    def test_build_rejects_broken(self):
        from aa import llm
        from aa.llm import translate
        ids = ["Привет {p0}", "Пока"]

        def fake(prompt, tag, **kw):
            return llm.Result(True, text='{"0": "Hello", "1": "Bye"}')   # в первом потеряна подстановка
        with mock.patch.object(self.i18n, "msgids", return_value=ids), mock.patch.object(llm, "run", fake):
            done, failed = translate.build("en")
        self.assertEqual((done, failed), (1, 1))
        self.assertEqual(self.i18n.catalog("en"), {"Пока": "Bye"})
        with mock.patch.object(self.i18n, "msgids", return_value=ids):
            self.assertEqual(self.i18n.missing("en"), 1)        # сломанный перевод снова в очереди

    def test_send_does_not_call_model(self):
        from aa import llm
        self.i18n.set_lang("en")
        with mock.patch.object(llm, "run") as run, mock.patch.object(telegram, "api", return_value={"message_id": 1}),                 mock.patch.dict("os.environ", {"TG_CHAT_ID": "1"}):
            telegram.send("Привет", [[("Да", "x:1")]])
        run.assert_not_called()

    def test_detect(self):
        from aa import core
        self.i18n.detect("pl-PL")
        self.assertEqual(self.i18n.lang(), "pl")
        self.i18n.detect("en")                                  # уже выбран: не меняется
        self.assertEqual(core.kv_get(core.db(), "ui_lang"), "pl")

    def test_repo_catalogs_valid(self):
        import json
        from pathlib import Path
        for f in (Path(__file__).resolve().parents[1] / "locales").glob("*.json"):
            for src, dst in json.loads(f.read_text(encoding="utf-8")).items():
                self.assertTrue(self.i18n.placeholders_ok(src, dst), f"{f.name}: {src[:60]}")


class LiveMode(TempEnv):
    def setUp(self):
        super().setUp()
        (self.tmp / "config.toml").write_bytes((core.ROOT / "config.example.toml").read_bytes())   # live = false
        for p in (mock.patch.object(core, "ROOT", self.tmp), mock.patch.object(core, "PROFILE", self.tmp / "profile"),
                  mock.patch.object(telegram, "send", lambda t, b=None: self.sent.append((t, b)))):
            p.start()
            self._patches.append(p)
        self.sent = []

    def live(self):
        return core.load_config()["mode"]["live"]

    def test_precedence_and_buttons(self):
        con = core.db()
        self.assertFalse(self.live())                                   # config.toml
        bot_router.handle_callback({"id": "1", "data": "lv:ask:", "message": {}})
        self.assertIn("lv:on:", str(self.sent[-1][1]))                 # сначала подтверждение
        self.assertFalse(self.live())
        with mock.patch.object(telegram, "api"):
            bot_router.handle_callback({"id": "1", "data": "lv:on:", "message": {}})
        self.assertTrue(self.live())                                    # режим из бота поверх config.toml
        (self.tmp / "profile" / "search.toml").write_text("[mode]\nlive = false\n", encoding="utf-8")
        self.assertFalse(self.live())                                   # профиль может запретить
        text, buttons = bot_cmd.live_text(con)
        self.assertEqual(buttons, [])
        (self.tmp / "profile" / "search.toml").unlink()
        with mock.patch.object(telegram, "api"):
            bot_router.handle_callback({"id": "1", "data": "lv:off:", "message": {}})
        self.assertFalse(self.live())


class KeyAwait(TempEnv):
    def setUp(self):
        super().setUp()
        self.sent, self.api = [], []
        for p in (mock.patch.object(telegram, "send", lambda t, b=None: self.sent.append(t)),
                  mock.patch.object(telegram, "api", lambda method, **kw: self.api.append(method) or {}),
                  mock.patch.object(bot_ai_chat, "start_claude", lambda t, new: self.sent.append(f"CLAUDE:{t}"))):
            p.start()
            self._patches.append(p)

    def test_chat_message_is_not_a_key(self):
        con = core.db()
        core.kv_set(con, "await_edit", "w:key_superjob")
        with mock.patch("aa.keys.on_text") as on_text, mock.patch("aa.apply.owner.take_reply", return_value=None):
            bot_router.handle_text(msg("как дела?"))
        on_text.assert_not_called()
        self.assertNotIn("deleteMessage", self.api)                      # обычное сообщение не удаляется
        self.assertEqual(core.kv_get(con, "await_edit"), "")
        self.assertEqual(self.sent[-1], "CLAUDE:как дела?")

    def test_real_key_is_taken_and_deleted(self):
        core.kv_set(core.db(), "await_edit", "w:key_superjob")
        with mock.patch("aa.keys.on_text", return_value="ok") as on_text:
            bot_router.handle_text(msg("v3.r.137000000.abcdef0123456789abcdef"))
        on_text.assert_called_once()
        self.assertIn("deleteMessage", self.api)

    def test_check_rejects_non_ascii(self):
        from aa import keys
        self.assertFalse(keys._check("superjob", "как дела?"))


class MainMenu(TempEnv):
    def setUp(self):
        super().setUp()
        self.sent, self.api = [], []
        (self.tmp / "config.toml").write_bytes((core.ROOT / "config.example.toml").read_bytes())
        for p in (mock.patch.object(core, "ROOT", self.tmp), mock.patch.object(core, "PROFILE", self.tmp / "profile"),
                  mock.patch.object(telegram, "send", lambda t, b=None: self.sent.append((t, b))),
                  mock.patch.object(telegram, "api", lambda method, **kw: self.api.append((method, kw)) or {})):
            p.start()
            self._patches.append(p)

    def test_main_view(self):
        text, buttons = bot_cmd.main_view(core.db())
        self.assertIn("AutoApply", text)
        self.assertIn("Поиска ещё не было", text)
        datas = [d for row in buttons for _, d in row]
        self.assertIn("mn:queue:", datas)
        self.assertIn("mn:run:", datas)

    def test_main_button_opens_command(self):
        with mock.patch("aa.report.stats_text", return_value="СТАТ"):
            bot_router.handle_callback({"id": "1", "data": "mn:stats:", "message": {}})
        self.assertEqual(self.sent[-1][0], "СТАТ")

    def test_set_commands(self):
        bot_cmd.set_commands()
        method, kw = self.api[-1]
        self.assertEqual(method, "setMyCommands")
        self.assertEqual([c["command"] for c in kw["commands"]], ["menu", "queue", "profiles", "settings"])

    def test_friendly_error(self):
        upd = [{"update_id": 1, "message": {"text": "/stats", "chat": {"id": 1}, "from": {"id": 1}, "message_id": 1}}]
        with mock.patch.object(telegram, "api", side_effect=lambda method, **kw: upd if method == "getUpdates" else {}), \
                mock.patch.dict("os.environ", {"TG_CHAT_ID": "1"}), \
                mock.patch.object(bot_router, "handle_text", side_effect=UnicodeEncodeError("ascii", "х", 0, 1, "x")):
            bot_router.process_updates()
        self.assertIn("Не получилось обработать", self.sent[-1][0])
        self.assertNotIn("ascii", self.sent[-1][0])


class InstallVsSettings(TempEnv):
    def setUp(self):
        super().setUp()
        (self.tmp / "config.toml").write_bytes((core.ROOT / "config.example.toml").read_bytes())
        self.sent = []
        for p in (mock.patch.object(core, "ROOT", self.tmp), mock.patch.object(core, "PROFILE", self.tmp / "profile"),
                  mock.patch.object(telegram, "send", lambda t, b=None: self.sent.append((t, b)))):
            p.start()
            self._patches.append(p)

    def test_install_button_only_while_steps_left(self):
        from aa.bot import setup_wizard
        with mock.patch.object(setup_wizard, "steps", return_value=(["x"], [[("a", "w:hh:")]])):
            datas = [d for row in bot_cmd.main_view(core.db())[1] for _, d in row]
        self.assertIn("mn:setup:", datas)
        with mock.patch.object(setup_wizard, "steps", return_value=([], [])):
            datas = [d for row in bot_cmd.main_view(core.db())[1] for _, d in row]
        self.assertNotIn("mn:setup:", datas)
        self.assertIn("mn:go:settings", datas)
        self.assertIn("mn:go:profile", datas)

    def test_settings_screen(self):
        from aa.bot import setup_wizard
        text, rows = setup_wizard.settings()
        datas = [d for row in rows for _, d in row]
        for d in ("mn:lang:", "mn:live:", "mn:go:accounts", "mn:go:main"):
            self.assertIn(d, datas)
        self.assertNotIn("w:profile:", datas)                       # профильное не в общей настройке
        from aa.bot.screens import profile_view
        text, rows = profile_view(core.db())
        pdatas = [d for row in rows for _, d in row]
        for d in ("w:facts:", "w:profile:", "mn:alerts:", "w:pf_lists:", "mn:salary:", "mn:go:profiles", "mn:go:main"):
            self.assertIn(d, pdatas)
        with mock.patch.object(setup_wizard, "_hh_ok", return_value=True):
            text, rows = setup_wizard.accounts()
        self.assertIn("✅ <b>hh.ru</b>", text)
        self.assertIn("w:hh:", [d for row in rows for _, d in row])


class RunTwice(TempEnv):
    def test_second_press_says_already_running(self):
        import os as _os
        sent = []
        (self.tmp / "work").mkdir()
        (self.tmp / "work" / "run.lock").write_text(str(_os.getpid()))   # живой процесс: этот
        with mock.patch.object(bot_cmd, "ROOT", self.tmp), mock.patch.object(telegram, "send", lambda t, b=None: sent.append(t)),                 mock.patch.object(bot_cmd.subprocess, "Popen") as popen:
            bot_router.handle_text({"text": "/run", "chat": {"id": 1}, "message_id": 1})
        popen.assert_not_called()
        self.assertIn("уже идёт", sent[-1])


class Navigation(TempEnv):
    def test_go_edits_in_place(self):
        (self.tmp / "config.toml").write_bytes((core.ROOT / "config.example.toml").read_bytes())
        calls = []
        with mock.patch.object(core, "ROOT", self.tmp), mock.patch.object(core, "PROFILE", self.tmp / "profile"),                 mock.patch.object(telegram, "api", lambda method, **kw: calls.append((method, kw)) or {}),                 mock.patch.object(telegram, "send") as send:
            bot_router.handle_callback({"id": "1", "data": "mn:go:profile", "message": {"chat": {"id": 1}, "message_id": 7}})
        send.assert_not_called()                                        # не новое сообщение
        edit = [kw for m, kw in calls if m == "editMessageText"][0]
        self.assertEqual(edit["message_id"], 7)
        self.assertIn("Профиль", edit["text"])


class FormDraftButton(TempEnv):
    def test_slow_draft_runs_in_background(self):
        from aa.apply import hr_forms
        calls = []
        started = []
        with mock.patch.object(hr_forms, "get", return_value=None), mock.patch.object(telegram, "api", lambda m, **kw: calls.append(m) or {}), \
                mock.patch.object(bot_queue, "form_view", return_value=("т", [])) as fv, \
                mock.patch.object(bot_queue.threading, "Thread", lambda target, daemon: started.append(target) or mock.Mock()):
            bot_router.handle_callback({"id": "1", "data": "m:form:c5:a:0", "message": {"chat": {"id": 1}, "message_id": 2}})
        self.assertIn("answerCallbackQuery", calls)          # ответ на нажатие сразу
        fv.assert_not_called()                               # черновик не в основном потоке
        self.assertEqual(len(started), 1)

    def test_cached_draft_opens_at_once(self):
        from aa.apply import hr_forms
        with mock.patch.object(hr_forms, "get", return_value={"items": []}), mock.patch.object(telegram, "api", return_value={}), \
                mock.patch.object(bot_queue, "form_view", return_value=("т", [])) as fv:
            bot_router.handle_callback({"id": "1", "data": "m:form:c5:a:0", "message": {"chat": {"id": 1}, "message_id": 2}})
        fv.assert_called_once()


class LockedForm(TempEnv):
    def test_card_shows_lock_instead_of_button(self):
        from aa.apply import hr_forms
        con = core.db()
        con.execute("INSERT INTO chat_replies (chat_id, message_id, vacancy, question, answer, status, created_at) VALUES (?,?,?,?,?,?,?)",
                    ("n1", 1, "ML Engineer — Х", "Работодатель: заполните https://forms.gle/abc", "Спасибо", "pending", "2026"))
        con.commit()
        rid = con.execute("SELECT rowid FROM chat_replies").fetchone()[0]
        text, buttons = bot_queue.menu_view("a", 0)
        self.assertIn("m:form:", str(buttons))                       # анкету ещё не проверяли: кнопка есть
        core.kv_set(con, f"form_blocked:{rid}", "https://forms.gle/abc")
        text, buttons = bot_queue.menu_view("a", 0)
        self.assertNotIn("m:form:", str(buttons))
        self.assertIn("входа в Google", text)
        self.assertEqual(hr_forms.blocked(con, rid), "https://forms.gle/abc")

    def test_profile_screen_has_no_duplicate_new(self):
        from aa.bot.screens import profile_view
        (self.tmp / "config.toml").write_bytes((core.ROOT / "config.example.toml").read_bytes())
        with mock.patch.object(core, "ROOT", self.tmp), mock.patch.object(core, "PROFILE", self.tmp / "profile"):
            _, rows = profile_view(core.db())
        self.assertNotIn("w:prn:", [d for row in rows for _, d in row])


class NoSqlInBot(unittest.TestCase):
    def test_bot_uses_access_functions(self):
        """Интерфейс бота не ходит в базу напрямую: вакансии — aa/vacancies.py, переписки и письма — aa/replies/."""
        import re
        from aa.core import ROOT
        hits = [f"{p.name}:{i}" for p in (ROOT / "aa" / "bot").glob("*.py")
                for i, ln in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
                if re.search(r"\.execute\(|\b(SELECT|UPDATE|INSERT|DELETE)\s", ln)]
        self.assertEqual(hits, [])
