"""Повторное нажатие уже выбранной кнопки настроек не должно ронять обработчик."""
from unittest import mock

from aiogram.exceptions import TelegramBadRequest
from asgiref.sync import async_to_sync
from django.test import SimpleTestCase

from tgbot.bot import settings_handlers

NOT_MODIFIED = ("Bad Request: message is not modified: specified new message content and "
                "reply markup are exactly the same as a current content and reply markup of the message")


def _callback(data, edit_error=None):
    cb = mock.Mock()
    cb.data = data
    cb.message.chat.id = 555
    cb.message.edit_reply_markup = mock.AsyncMock(side_effect=edit_error)
    cb.answer = mock.AsyncMock()
    return cb


class SettingsNotModifiedTests(SimpleTestCase):
    def _run(self, handler, cb):
        profile = mock.Mock(user_id=1)
        with mock.patch.object(settings_handlers, 'get_telegram_profile', mock.AsyncMock(return_value=profile)), \
                mock.patch.object(settings_handlers, 'get_lang_by_chat', mock.AsyncMock(return_value='ru')), \
                mock.patch.object(settings_handlers, '_update_level', mock.AsyncMock(return_value=mock.Mock())), \
                mock.patch.object(settings_handlers, '_toggle_field', mock.AsyncMock(return_value=mock.Mock())), \
                mock.patch.object(settings_handlers, 'get_settings_markup', return_value=None):
            async_to_sync(handler)(cb)

    def test_level_same_value_is_answered_without_error(self):
        cb = _callback('pref_level:all', TelegramBadRequest(method=mock.Mock(), message=NOT_MODIFIED))
        self._run(settings_handlers.change_pref_level, cb)
        cb.answer.assert_awaited_once()

    def test_toggle_same_markup_is_answered_without_error(self):
        cb = _callback('toggle_pref:shipped_cn', TelegramBadRequest(method=mock.Mock(), message=NOT_MODIFIED))
        self._run(settings_handlers.toggle_preference, cb)
        cb.answer.assert_awaited_once()

    def test_other_bad_request_still_raises(self):
        cb = _callback('pref_level:all', TelegramBadRequest(method=mock.Mock(), message="Bad Request: chat not found"))
        with self.assertRaises(TelegramBadRequest):
            self._run(settings_handlers.change_pref_level, cb)

    def test_normal_edit_is_answered(self):
        cb = _callback('pref_level:selective')
        self._run(settings_handlers.change_pref_level, cb)
        cb.message.edit_reply_markup.assert_awaited_once()
        cb.answer.assert_awaited_once()
