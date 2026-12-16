"""Кнопки владельца в боте: права, разбор id, отсутствие сети."""
from unittest import mock

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from ops.models import FixRequest, NotificationPause
from register.models import UserProfile
from tgbot.bot import ops_handlers
from tgbot.models import TelegramProfile

User = get_user_model()
S = FixRequest.Status
O = NotificationPause.Outcome
OWNER_CHAT = 7001
GROUP_CHAT = -100500


def cb(data, chat_id=OWNER_CHAT, user_id=OWNER_CHAT, with_message=True):
    c = mock.Mock()
    c.data = data
    c.from_user.id = user_id
    c.answer = mock.AsyncMock()
    if with_message:
        c.message.chat.id = chat_id
    else:
        c.message = None
    return c


class OpsHandlersTests(TestCase):
    def setUp(self):
        boss = User.objects.create_user('boss', password='pw-test-123')
        UserProfile.objects.update_or_create(user=boss, defaults={'role': UserProfile.ROLE_MAIN_ADMIN})
        TelegramProfile.objects.create(user=boss, telegram_chat_id=OWNER_CHAT, is_active=True)
        self.fix = FixRequest.objects.create(summary='s', plan='p', version='1', status=S.PENDING)
        now = timezone.now()
        self.pause = NotificationPause.objects.create(
            reason='r', started_at=now, until=now, outcome=O.HELD)
        for target in ('ops.alerts.edit_owner_messages', 'ops.alerts.send_owner'):
            p = mock.patch(target, return_value=[])
            p.start()
            self.addCleanup(p.stop)

    def run_fix(self, c):
        async_to_sync(ops_handlers.on_fix_stop)(c)

    def run_pause(self, c):
        async_to_sync(ops_handlers.on_pause_decide)(c)

    def status(self):
        self.fix.refresh_from_db()
        return self.fix.status

    def test_stop_from_owner_chat(self):
        c = cb(f'opsfix:stop:{self.fix.pk}')
        self.run_fix(c)
        self.assertEqual(self.status(), S.STOPPED)
        c.answer.assert_awaited_once()

    def test_stop_from_foreign_chat_refused(self):
        c = cb(f'opsfix:stop:{self.fix.pk}', chat_id=999, user_id=999)
        self.run_fix(c)
        self.assertEqual(self.status(), S.PENDING)
        c.answer.assert_awaited_once()

    def test_stop_from_extra_chat_allowed(self):
        with self.settings(OPS_ALERT_CHAT_IDS=str(GROUP_CHAT)):
            c = cb(f'opsfix:stop:{self.fix.pk}', chat_id=GROUP_CHAT, user_id=555)
            self.run_fix(c)
        self.assertEqual(self.status(), S.STOPPED)

    def test_stop_message_none_only_answers(self):
        c = cb(f'opsfix:stop:{self.fix.pk}', with_message=False)
        self.run_fix(c)
        c.answer.assert_awaited_once()
        self.assertEqual(self.status(), S.STOPPED)

    def test_stop_message_none_foreign_refused(self):
        c = cb(f'opsfix:stop:{self.fix.pk}', user_id=999, with_message=False)
        self.run_fix(c)
        c.answer.assert_awaited_once()
        self.assertEqual(self.status(), S.PENDING)

    def test_non_numeric_id(self):
        for fn, data in ((self.run_fix, 'opsfix:stop:abc'), (self.run_pause, 'opsnotif:drop:x')):
            c = cb(data)
            fn(c)
            c.answer.assert_awaited_once()
        self.assertEqual(self.status(), S.PENDING)

    def test_extra_segments_refused(self):
        """Ревью FINAL M8: «opsfix:stop:1:<id>» не читается как id из последнего сегмента."""
        self.assertIsNone(ops_handlers._parse_id('opsfix:stop:1:2'))
        self.assertEqual(ops_handlers._parse_id('opsfix:stop:2'), 2)
        c = cb(f'opsfix:stop:1:{self.fix.pk}')
        self.run_fix(c)
        c.answer.assert_awaited_once()
        self.assertEqual(self.status(), S.PENDING)
        c = cb(f'opsnotif:drop:1:{self.pause.pk}')
        self.run_pause(c)
        c.answer.assert_awaited_once()
        self.pause.refresh_from_db()
        self.assertEqual(self.pause.outcome, O.HELD)

    def test_drop_by_owner(self):
        c = cb(f'opsnotif:drop:{self.pause.pk}')
        self.run_pause(c)
        self.pause.refresh_from_db()
        self.assertEqual(self.pause.outcome, O.OWNER_DROPPED)

    def test_send_by_owner(self):
        self.run_pause(cb(f'opsnotif:send:{self.pause.pk}'))
        self.pause.refresh_from_db()
        self.assertEqual(self.pause.outcome, O.OWNER_SENT)

    def test_drop_from_non_recipient_in_allowed_group_refused(self):
        with self.settings(OPS_ALERT_CHAT_IDS=str(GROUP_CHAT)):
            c = cb(f'opsnotif:drop:{self.pause.pk}', chat_id=GROUP_CHAT, user_id=555)
            self.run_pause(c)
        self.pause.refresh_from_db()
        self.assertEqual(self.pause.outcome, O.HELD)
        c.answer.assert_awaited_once()

    def test_pause_message_none(self):
        c = cb(f'opsnotif:send:{self.pause.pk}', with_message=False)
        self.run_pause(c)
        c.answer.assert_awaited_once()
        self.pause.refresh_from_db()
        self.assertEqual(self.pause.outcome, O.OWNER_SENT)
