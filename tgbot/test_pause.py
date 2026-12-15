"""Пауза уведомлений в воркерах бота: сбой тика не глушит отправку; напоминания при паузе."""
import datetime
from unittest import mock

from asgiref.sync import async_to_sync
from django.test import TestCase
from django.utils import timezone

from ops.models import NotificationPause
from tgbot.bot.workers import notifications, reminders


class _StopLoop(BaseException):
    """Прерывает бесконечный цикл воркера на первом sleep."""


def _pause(until_delta):
    now = timezone.now()
    return NotificationPause.objects.create(
        reason='deploy', started_at=now - datetime.timedelta(minutes=10),
        until=now + until_delta)


class NotificationWorkerTickTests(TestCase):
    def _run_once(self, tick_side_effect=None):
        send = mock.AsyncMock(return_value=0)
        with mock.patch.object(notifications, 'refresh_db_connections', mock.AsyncMock()), \
                mock.patch.object(notifications, 'send_pending_notifications', send), \
                mock.patch.object(notifications, 'pause_tick', side_effect=tick_side_effect) as tick, \
                mock.patch.object(notifications.asyncio, 'sleep',
                                  mock.AsyncMock(side_effect=_StopLoop)), \
                self.assertRaises(_StopLoop):
            async_to_sync(notifications.notification_worker)(mock.Mock(), interval=1)
        return send, tick

    def test_tick_called_each_pass(self):
        send, tick = self._run_once()
        tick.assert_called_once()
        send.assert_awaited_once()

    def test_tick_failure_does_not_block_sending(self):
        with self.assertLogs(notifications.logger, level='WARNING') as logs:
            send, tick = self._run_once(tick_side_effect=RuntimeError('db'))
        tick.assert_called_once()
        send.assert_awaited_once()
        self.assertTrue(any('pause' in line.lower() for line in logs.output))


class RemindersPauseTests(TestCase):
    def _run_once(self):
        check = mock.AsyncMock()
        with mock.patch.object(reminders, 'refresh_db_connections', mock.AsyncMock()), \
                mock.patch.object(reminders, 'check_and_send_reminders', check), \
                mock.patch.object(reminders.asyncio, 'sleep', mock.AsyncMock(side_effect=_StopLoop)), \
                self.assertRaises(_StopLoop):
            async_to_sync(reminders.reminders_worker)(mock.Mock(), interval_hours=1)
        return check

    def test_reminders_skip_when_paused(self):
        _pause(datetime.timedelta(minutes=20))
        self.assertFalse(self._run_once().await_count)

    def test_reminders_not_skipped_after_until(self):
        _pause(-datetime.timedelta(minutes=1))  # срок вышел, tick ещё не снял
        self.assertEqual(self._run_once().await_count, 1)

    def test_reminders_run_without_pause(self):
        self.assertEqual(self._run_once().await_count, 1)
