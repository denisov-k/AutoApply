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
