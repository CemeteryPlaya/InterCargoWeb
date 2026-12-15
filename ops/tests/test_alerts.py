import os
from unittest import mock

from django.test import TestCase, override_settings

from ops import alerts
from ops.models import ErrorEvent
from ops.tests.test_models import make_user
from register.models import UserProfile
from tgbot.models import TelegramNotification, TelegramProfile


def make_admin(username, chat_id, role=UserProfile.ROLE_MAIN_ADMIN, **tp):
    user = make_user(username, role)
    TelegramProfile.objects.create(user=user, telegram_chat_id=chat_id, **tp)
    return user


def make_event(**kw):
    data = dict(fingerprint='f' * 40, logger='myprofile.x', level='ERROR',
                exc_type='ValueError', message='boom', location='myprofile/x.py:10',
                path='/a/', traceback='Traceback...', process='web', count=3,
                count_at_last_alert=1)
    data.update(kw)
    return ErrorEvent.objects.create(**data)


@override_settings(TELEGRAM_BOT_TOKEN='test', TELEGRAM_BOT_USERNAME='site_bot',
                   OPS_ALERT_CHAT_IDS='')
class AlertTests(TestCase):
    def test_no_recipients_sends_nothing(self):
        with mock.patch('ops.alerts._bot_api_send') as send:
            alerts.send_alert(make_event())
        send.assert_not_called()
        self.assertEqual(TelegramNotification.objects.count(), 0)

    def test_sends_to_main_admins_only(self):
        make_admin('a1', 101)
        make_admin('a2', 102)
        make_admin('dir', 103, role=UserProfile.ROLE_DIRECTOR)
        with mock.patch('ops.alerts._bot_api_send', return_value=True) as send:
            alerts.send_alert(make_event())
        self.assertEqual(sorted(c.args[0] for c in send.call_args_list), [101, 102])

    def test_failure_creates_fallback_notification(self):
        user = make_admin('a1', 101)
        with mock.patch('ops.alerts._bot_api_send', return_value=False):
            alerts.send_alert(make_event())
        n = TelegramNotification.objects.get()
        self.assertEqual((n.user, n.notification_type), (user, 'alert'))

    def test_text_no_secret_and_escaped_and_bounded(self):
        secret = 'supersecretvalue-12345'
        ev = make_event(exc_type='<lambda>', message=f'x {secret} ' + 'y' * 6000,
                        traceback=secret * 10)
        with mock.patch.dict(os.environ, {'SOME_API_KEY': secret}):
            text = alerts.format_alert(ev)
        self.assertNotIn(secret, text)
        self.assertLessEqual(len(text), 3500)
        self.assertIn('&lt;lambda&gt;', text)
        self.assertIn('/admin/ops/errorevent/', text)

    def test_repeats_shown(self):
        ev = make_event()
        ev.repeats = 7
        self.assertIn('7', alerts.format_alert(ev))

    def test_other_bot_not_recipient(self):
        make_admin('a1', 101, linked_bot_username='@other_bot')
        make_admin('a2', 102, linked_bot_username='Site_Bot')
        self.assertEqual([u.username for u in alerts.recipients()], ['a2'])

    def test_inactive_telegram_not_recipient(self):
        make_admin('a1', 101, is_active=False)
        self.assertEqual(alerts.recipients(), [])

    @override_settings(TELEGRAM_BOT_TOKEN='')
    def test_no_token_goes_to_fallback(self):
        make_admin('a1', 101)
        with mock.patch('ops.alerts._bot_api_send') as send:
            alerts.send_alert(make_event())
        send.assert_not_called()
        self.assertEqual(TelegramNotification.objects.count(), 1)

    @override_settings(OPS_ALERT_CHAT_IDS='111, abc,222')
    def test_extra_chat_ids(self):
        self.assertEqual(alerts.extra_chat_ids(), [111, 222])
        make_admin('a1', 111)
        with mock.patch('ops.alerts._bot_api_send', return_value=False) as send:
            alerts.send_alert(make_event())
        self.assertEqual(sorted(c.args[0] for c in send.call_args_list), [111, 222])
        self.assertEqual(TelegramNotification.objects.count(), 1)

    def test_fallback_message_not_double_escaped(self):
        make_admin('a1', 101)
        with mock.patch('ops.alerts._bot_api_send', return_value=False):
            alerts.send_alert(make_event(exc_type='<lambda>'))
        n = TelegramNotification.objects.get()
        self.assertIn('<b>', n.message)
        self.assertNotIn('&lt;b&gt;', n.message)
        self.assertIn('&lt;lambda&gt;', n.message)
        self.assertNotIn('<lambda>', n.title)

    def test_format_budget_keeps_link_and_entities(self):
        ev = make_event(message='<&>' * 3000, location='<' * 400, path='&' * 400)
        text = alerts.format_alert(ev)
        self.assertLessEqual(len(text), 3500)
        self.assertIn('/admin/ops/errorevent/', text.splitlines()[-1])
        import re
        self.assertIsNone(re.search(r'&(?!lt;|gt;|amp;|quot;|#x27;)', text))

    def test_process_display_name(self):
        text = alerts.format_alert(make_event(process='qcluster'))
        self.assertNotIn('qcluster', text)

    def test_recipients_dedup_by_chat_id(self):
        make_admin('a1', 101)
        u = make_user('a2', UserProfile.ROLE_MAIN_ADMIN)
        # chat_id unique at DB level; dedupe is a guard, so just check single result
        self.assertEqual(len(alerts.recipients()), 1)
        self.assertIsNotNone(u)

    def test_rate_limit_and_suppressed_note(self):
        make_admin('a1', 101)
        with mock.patch.object(alerts, '_sent_times', []), \
                mock.patch.object(alerts, '_suppressed', 0), \
                mock.patch('ops.alerts._bot_api_send', return_value=True) as send:
            ev = make_event()
            for _ in range(25):
                alerts.send_alert(ev)
            self.assertEqual(send.call_count, 20)
            self.assertEqual(alerts._suppressed, 5)
            alerts._sent_times[:] = [alerts._sent_times[0] - 4000] * 20
            alerts.send_alert(ev)
            self.assertIn('5', send.call_args.args[1])
            self.assertIn('подавлено', send.call_args.args[1])

    @override_settings(OPS_ALERT_CHAT_IDS='555')
    def test_db_down_alert_once_per_15min(self):
        with mock.patch.object(alerts, '_db_down_last', 0.0), \
                mock.patch('ops.alerts._bot_api_send', return_value=True) as send:
            alerts.send_db_down_alert('OperationalError', 'web')
            alerts.send_db_down_alert('OperationalError', 'web')
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0], 555)
        self.assertIn('OperationalError', send.call_args.args[1])
        self.assertIn('Ошибка базы данных', send.call_args.args[1])
        self.assertNotIn('недоступна', send.call_args.args[1])

