"""Маршрутизация бота: команды, ожидания ответа (секреты, ответы в формы), задачи для Claude, кнопки."""
from unittest import mock

from base import TempEnv

from aa import bot, core


def msg(text="", **kw):
    return {"text": text, "chat": {"id": 1}, "message_id": 10, **kw}


class Router(TempEnv):
    def setUp(self):
        super().setUp()
        self.sent, self.api = [], []
        self._patches += [mock.patch.object(bot, "send", lambda t, b=None: self.sent.append(t)),
                          mock.patch.object(bot, "_api", lambda method, **kw: self.api.append(method) or {}),
                          mock.patch.object(bot, "_start_claude", lambda t, new: self.sent.append(f"CLAUDE:{t}"))]
        for p in self._patches[-3:]:
            p.start()
        self.con = core.db()

    def test_longer_prefix_wins(self):
        names = [p for p, _ in bot.COMMANDS]
        self.assertLess(names.index("/profiles"), names.index("/profile"))
        with mock.patch("aa.profile_wizard.start") as start:
            bot._handle_text(msg("/profile"))
        start.assert_called_once()

    def test_plain_text_goes_to_claude(self):
        bot._handle_text(msg("найди мне каналы"))
        self.assertEqual(self.sent, ["CLAUDE:найди мне каналы"])

    def test_secret_await_deletes_message_and_skips_forms(self):
        core.kv_set(self.con, "await_edit", "w:mail_pass")
        with mock.patch("aa.setup_wizard.on_text") as on_text, mock.patch("aa.owner.take_reply") as take:
            bot._handle_text(msg("app-password"))
        on_text.assert_called_once_with("mail_pass", "app-password")
        take.assert_not_called()                       # пароль не уходит в ответ на вопрос из формы
        self.assertIn("deleteMessage", self.api)
        self.assertEqual(core.kv_get(self.con, "await_edit"), "")

    def test_non_secret_await(self):
        core.kv_set(self.con, "await_edit", "s:")
        with mock.patch("aa.salary.on_text", return_value="ok") as on_text, mock.patch("aa.owner.take_reply", return_value=None):
            bot._handle_text(msg("300000"))
        on_text.assert_called_once()
        self.assertNotIn("deleteMessage", self.api)

    def test_unknown_await_is_reset(self):
        core.kv_set(self.con, "await_edit", "zz:1")
        with mock.patch("aa.owner.take_reply", return_value=None):
            bot._handle_text(msg("привет"))
        self.assertEqual(core.kv_get(self.con, "await_edit"), "")
        self.assertEqual(self.sent, ["CLAUDE:привет"])

    def test_document_only_when_waiting_resume(self):
        bot._handle_text(msg(document={"file_id": "x", "file_name": "cv.pdf"}))
        self.assertIn("/facts", self.sent[-1])

    def test_callback_dispatch(self):
        with mock.patch("aa.setup_wizard.on_button", return_value="готово") as on_button:
            bot._handle_callback({"id": "1", "data": "w:prs:основной", "message": {"chat": {"id": 1}, "message_id": 5}})
        on_button.assert_called_once_with("prs", "основной")
        self.assertIn("answerCallbackQuery", self.api)


class Language(TempEnv):
    def setUp(self):
        super().setUp()
        self.api = []
        p = mock.patch.object(bot, "_api", lambda method, **kw: self.api.append((method, kw)) or {"message_id": 1})
        p.start()
        self._patches.append(p)
        self._patches.append(mock.patch.dict("os.environ", {"TG_CHAT_ID": "1"}))
        self._patches[-1].start()

    def test_ru_no_translation(self):
        from aa import llm
        with mock.patch.object(llm, "run") as run:
            bot.send("Привет", [[("Да", "x:1")]])
        run.assert_not_called()
        self.assertEqual(self.api[-1][1]["text"], "Привет")

    def test_translate_and_cache(self):
        from aa import i18n, llm
        i18n.set_lang("en")
        ok = llm.Result(True, text='{"text": "Hello", "buttons": ["Yes"]}')
        with mock.patch.object(llm, "run", return_value=ok) as run:
            bot.send("Привет", [[("Да", "x:1")]])
            bot.send("Привет", [[("Да", "x:1")]])
        self.assertEqual(run.call_count, 1)                     # второй раз из кэша
        kw = self.api[-1][1]
        self.assertEqual(kw["text"], "Hello")
        self.assertEqual(kw["reply_markup"]["inline_keyboard"][0][0], {"text": "Yes", "callback_data": "x:1"})

    def test_failed_translation_sends_original(self):
        from aa import i18n, llm
        i18n.set_lang("de")
        with mock.patch.object(llm, "run", return_value=llm.Result(False, error="limit")):
            bot.send("Привет")
        self.assertEqual(self.api[-1][1]["text"], "Привет")

    def test_detect(self):
        from aa import core, i18n
        i18n.detect("pl-PL")
        self.assertEqual(i18n.lang(), "pl")
        i18n.detect("en")                                        # уже выбран: не меняется
        self.assertEqual(core.kv_get(core.db(), "ui_lang"), "pl")
