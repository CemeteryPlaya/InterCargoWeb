"""Кратковременные сбои Telegram (502, таймаут) — не ошибка, пока уведомление не потеряно."""
import logging
from datetime import timedelta
from unittest import mock

from aiogram.exceptions import TelegramNetworkError, TelegramServerError
from asgiref.sync import async_to_sync
from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from tgbot.bot.logging_filters import TransientPollingFilter
from tgbot.bot.workers import notifications
from tgbot.models import TelegramNotification, TelegramProfile


class TransientSendTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='TG1')
        TelegramProfile.objects.create(user=self.user, telegram_chat_id=1, is_active=True)
        self.n = TelegramNotification.objects.create(
            user=self.user, title='T', message='M', notification_type='info')

    def _run(self, exc, times=1):
        bot = mock.Mock()
        bot.send_message = mock.AsyncMock(side_effect=exc)
        with mock.patch.object(notifications.asyncio, 'sleep', mock.AsyncMock()), \
                self.assertLogs(notifications.logger, level='WARNING') as logs:
            for _ in range(times):
                async_to_sync(notifications.send_pending_notifications)(bot)
        self.n.refresh_from_db()
        return [r.levelname for r in logs.records]

    def test_bad_gateway_does_not_lose_fresh_notification(self):
        levels = self._run(TelegramServerError(method=None, message='Bad Gateway'), times=8)
        self.assertEqual((self.n.is_sent, self.n.retry_count), (False, 0))
        self.assertNotIn('ERROR', levels)

    def test_bad_gateway_gives_up_on_old_notification_with_error(self):
        TelegramNotification.objects.filter(pk=self.n.pk).update(
            created_at=timezone.now() - timedelta(hours=2))
        levels = self._run(TelegramServerError(method=None, message='Bad Gateway'), times=5)
        self.assertTrue(self.n.is_sent)
        self.assertEqual(levels, ['WARNING'] * 4 + ['ERROR'])

    def test_timeout_counts_attempts_and_errors_only_when_lost(self):
        # при таймауте сообщение могло дойти — число повторов ограничено
        levels = self._run(TelegramNetworkError(method=None, message='timeout'), times=5)
        self.assertTrue(self.n.last_error.startswith('FAILED:'))
        self.assertEqual(levels, ['WARNING'] * 4 + ['ERROR'])

    def test_unexpected_exception_is_error_at_once(self):
        self.assertEqual(self._run(RuntimeError('bug')), ['ERROR'])


class PollingFilterTests(SimpleTestCase):
    def _level(self, flt, at, name='TelegramServerError'):
        record = logging.LogRecord('aiogram.dispatcher', logging.ERROR, __file__, 1,
                                   'Failed to fetch updates - %s: %s', (name, 'x'), None)
        with mock.patch('tgbot.bot.logging_filters.time.monotonic', return_value=at):
            self.assertTrue(flt.filter(record))
        return record.levelname

    def test_short_outage_is_warning_long_is_error(self):
        flt = TransientPollingFilter()
        self.assertEqual(self._level(flt, 1000), 'WARNING')
        self.assertEqual(self._level(flt, 1100), 'WARNING')
        self.assertEqual(self._level(flt, 1200), 'WARNING')
        self.assertEqual(self._level(flt, 1310), 'ERROR')

    def test_separate_outages_do_not_add_up(self):
        flt = TransientPollingFilter()
        self._level(flt, 1000)
        self.assertEqual(self._level(flt, 5000), 'WARNING')

    def test_other_errors_stay_errors(self):
        self.assertEqual(self._level(TransientPollingFilter(), 1000, 'TelegramConflictError'), 'ERROR')
