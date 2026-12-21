"""Пауза уведомлений (спека R1, 5.4): фильтр выборки воркеров, снятие, удержание окна, решения."""
import datetime
from unittest import mock

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.db import DatabaseError
from django.test import TestCase
from django.utils import timezone

from myprofile import push_queue
from myprofile.models import Notification, UserPushSubscription
from ops import notifications_pause as np
from ops.autofix_limits import ALMATY
from ops.models import NotificationPause
from ops.tests.test_tools_actions import ActionBase
from tgbot.bot.workers import notifications as tg_worker
from tgbot.models import TelegramNotification

PUSH_SUB = {'endpoint': 'https://fcm.googleapis.com/e', 'keys': {'p256dh': 'p', 'auth': 'a'}}

User = get_user_model()
O = NotificationPause.Outcome
MIN = datetime.timedelta(minutes=1)


def make_users(n, prefix='u', subscribe=False):
    users = User.objects.bulk_create([User(username=f'{prefix}{i}') for i in range(n)])
    users = list(User.objects.filter(username__in=[u.username for u in users]).order_by('id'))
    if subscribe:
        UserPushSubscription.objects.bulk_create([UserPushSubscription(user=u, subscription_data=PUSH_SUB) for u in users])
    return users


def tg(user, at, kind='info', message='m'):
    n = TelegramNotification.objects.create(user=user, title='t', message=message,
                                            notification_type=kind)
    TelegramNotification.objects.filter(pk=n.pk).update(created_at=at)
    return n


def push(user, at, message='m'):
    n = Notification.objects.create(user=user, message=message,
                                    push_status=Notification.PUSH_PENDING)
    Notification.objects.filter(pk=n.pk).update(created_at=at)
    return n


def tg_selected():
    """id строк, которые воркер Telegram взял в проход (с учётом среза [:100])."""
    _ready, _status, status_list, skip = async_to_sync(tg_worker._get_and_group_pending)()
    return {d['id'] for d in status_list} | set(skip)


def push_sent(limit=push_queue.BATCH_LIMIT):
    """Сообщения push, которые воркер попытался отправить в проход."""
    calls = []

    def fake(user, title, message, url):
        calls.append(message)
        return 'sent'
    with mock.patch('myprofile.views.push_subscribe.send_push', side_effect=fake):
        push_queue.send_pending_push(limit=limit)
    return calls


def pause(started, until, ended=None, outcome='', **kw):
    return NotificationPause.objects.create(
        reason='deploy', started_at=started, until=until, ended_at=ended, outcome=outcome, **kw)


def held(started, ended, deadline=None, recipients=60):
    return pause(started, started + datetime.timedelta(minutes=30), ended=ended, outcome=O.HELD,
                 held_recipients=recipients,
                 decision_deadline=deadline or timezone.now() + datetime.timedelta(hours=12))


class Base(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.user = User.objects.create_user('client', password='p')
        UserPushSubscription.objects.create(user=self.user, subscription_data=PUSH_SUB)
        patcher = mock.patch('ops.alerts._bot_api_send', return_value=False)
        self.bot_api = patcher.start()
        self.addCleanup(patcher.stop)


class ActivePauseTests(Base):
    def test_active_pause_blocks_tg_except_alert(self):
        pause(self.now - 10 * MIN, self.now + 20 * MIN)
        info = tg(self.user, self.now - 30 * MIN)
        alert = tg(self.user, self.now - 5 * MIN, kind='alert')
        self.assertEqual(tg_selected(), {alert.pk})
        info.refresh_from_db()
        self.assertFalse(info.is_sent)

    def test_active_pause_blocks_push(self):
        pause(self.now - 10 * MIN, self.now + 20 * MIN)
        p = push(self.user, self.now - 30 * MIN)
        self.assertEqual(push_sent(), [])
        p.refresh_from_db()
        self.assertEqual(p.push_status, Notification.PUSH_PENDING)

    def test_reminders_paused_only_while_active(self):
        self.assertFalse(np.reminders_paused())
        p = pause(self.now - 10 * MIN, self.now + 20 * MIN)
        self.assertTrue(np.reminders_paused())
        NotificationPause.objects.filter(pk=p.pk).update(until=self.now - MIN)
        self.assertFalse(np.reminders_paused())

    def test_no_pause_no_filter(self):
        self.assertIsNone(np.queue_filter('tg'))
        self.assertIsNone(np.queue_filter('push'))


class EndPauseTests(Base):
    def test_auto_end_by_until(self):
        p = pause(self.now - 40 * MIN, self.now - MIN)
        tg(self.user, self.now - 20 * MIN)
        np.tick()
        p.refresh_from_db()
        self.assertIsNotNone(p.ended_at)
        self.assertEqual(p.outcome, O.AUTO_SENT)
        self.assertIsNone(np.queue_filter('tg'))

    def test_end_le_50_recipients_sends(self):
        start = self.now - 30 * MIN
        p = pause(start, self.now + 30 * MIN)
        tg_users = make_users(20, 't')  # 20 + 5 общих с push + 25 только push = 50
        push_users = make_users(30, 'p', subscribe=True)
        no_sub = make_users(3, 'n')
        for u in tg_users + push_users[:5]:
            tg(u, start + MIN)
        for u in push_users + no_sub:
            push(u, start + MIN)
        for u in make_users(5, 'a'):  # тревоги не считаются
            tg(u, start + MIN, kind='alert')
        tg(make_users(1, 'old')[0], start - MIN)  # до окна не считается
        with mock.patch('ops.alerts.send_owner') as send_owner:
            np.end_pause(p, 'resume')
        p.refresh_from_db()
        self.assertEqual(p.outcome, O.AUTO_SENT)
        self.assertEqual(p.held_recipients, 50)
        send_owner.assert_not_called()
        self.assertIsNone(np.queue_filter('tg'))
        self.assertIsNone(np.queue_filter('push'))

    def test_end_gt_50_holds_only_window(self):
        start = self.now - 30 * MIN
        p = pause(start, self.now + 30 * MIN)
        window = [tg(u, start + MIN) for u in make_users(51, 'w')]
        before = tg(self.user, start - MIN)
        alert = tg(self.user, start + 2 * MIN, kind='alert')
        with mock.patch('ops.alerts.send_owner', return_value=[[1, 10]]) as send_owner:
            np.end_pause(p, 'resume')
        p.refresh_from_db()
        self.assertEqual(p.outcome, O.HELD)
        self.assertEqual(p.held_recipients, 51)
        self.assertEqual(p.messages, [[1, 10]])
        self.assertAlmostEqual((p.decision_deadline - p.ended_at).total_seconds(), 12 * 3600, delta=5)
        markup = send_owner.call_args.kwargs['reply_markup']
        datas = [b.get('callback_data') for row in markup['inline_keyboard'] for b in row]
        urls = [b.get('url') for row in markup['inline_keyboard'] for b in row]
        self.assertIn(f'opsnotif:send:{p.pk}', datas)
        self.assertIn(f'opsnotif:drop:{p.pk}', datas)
        self.assertTrue(any(u and u.endswith(f'/ops/pause/{p.pk}/') for u in urls))
        late = tg(self.user, self.now + 2 * MIN)  # после окна (ended_at + 1 мин)
        self.assertEqual(tg_selected(), {before.pk, alert.pk, late.pk})
        self.assertFalse(any(n.pk in tg_selected() for n in window))

    def test_end_pause_twice_is_noop(self):
        p = pause(self.now - 30 * MIN, self.now + 30 * MIN)
        np.end_pause(p, 'resume')
        p.refresh_from_db()
        first = p.ended_at
        np.end_pause(p, 'resume')
        p.refresh_from_db()
        self.assertEqual(p.ended_at, first)


class HeldFilterTests(Base):
    def test_held_filter_before_limit(self):
        start = self.now - 60 * MIN
        held(start, start + 10 * MIN)
        for i in range(101):
            tg(self.user, start + MIN + datetime.timedelta(seconds=i))
        outside = tg(self.user, start + 20 * MIN)
        self.assertEqual(tg_selected(), {outside.pk})

    def test_held_filter_before_limit_push(self):
        start = self.now - 60 * MIN
        held(start, start + 10 * MIN)
        for i in range(201):
            push(self.user, start + MIN + datetime.timedelta(seconds=i))
        push(self.user, start + 20 * MIN, message='outside')
        self.assertEqual(push_queue.BATCH_LIMIT, 200)
        self.assertEqual(push_sent(), ['outside'])

    def test_two_held_windows(self):
        s1 = self.now - 120 * MIN
        s2 = self.now - 60 * MIN
        held(s1, s1 + 10 * MIN)
        held(s2, s2 + 10 * MIN)
        in1 = tg(self.user, s1 + MIN)
        in2 = tg(self.user, s2 + MIN)
        slack = tg(self.user, s1 + 10 * MIN + datetime.timedelta(seconds=30))  # в запасе 1 мин
        between = tg(self.user, s1 + 30 * MIN)
        after = tg(self.user, s2 + 20 * MIN)
        alert = tg(self.user, s2 + MIN, kind='alert')
        got = tg_selected()
        self.assertEqual(got, {between.pk, after.pk, alert.pk})
        self.assertFalse({in1.pk, in2.pk, slack.pk} & got)

    def test_expired_unended_pause_holds_window(self):
        start = self.now - 60 * MIN
        pause(start, self.now - 10 * MIN)  # tick не вызывался
        before = tg(self.user, start - MIN)
        tg(self.user, start + MIN)
        tg(self.user, self.now - MIN)
        alert = tg(self.user, start + MIN, kind='alert')
        push(self.user, start - MIN, message='before')
        push(self.user, start + MIN, message='inside')
        self.assertEqual(tg_selected(), {before.pk, alert.pk})
        self.assertEqual(push_sent(), ['before'])

    def test_tick_failure_keeps_window_held(self):
        start = self.now - 60 * MIN
        p = pause(start, self.now - 10 * MIN)
        before = tg(self.user, start - MIN)
        tg(self.user, start + MIN)
        with mock.patch.object(np, 'end_pause', side_effect=DatabaseError('boom')):
            np.tick()
        p.refresh_from_db()
        self.assertIsNone(p.ended_at)
        self.assertEqual(tg_selected(), {before.pk})

    def test_filter_failure_means_no_pause(self):
        pause(self.now - 10 * MIN, self.now + 20 * MIN)
        info = tg(self.user, self.now - 30 * MIN)
        with mock.patch.object(NotificationPause.objects, 'filter', side_effect=DatabaseError('x')):
            self.assertIsNone(np.queue_filter('tg'))
            self.assertIsNone(np.queue_filter('push'))
            self.assertFalse(np.reminders_paused())
            self.assertEqual(tg_selected(), {info.pk})


class DecideTests(Base):
    def setUp(self):
        super().setUp()
        self.start = self.now - 60 * MIN
        self.p = held(self.start, self.start + 10 * MIN, recipients=99)
        NotificationPause.objects.filter(pk=self.p.pk).update(messages=[[1, 10]])
        self.in_tg = tg(self.user, self.start + MIN)
        self.in_alert = tg(self.user, self.start + MIN, kind='alert')
        self.out_tg = tg(self.user, self.start - MIN)
        self.in_push = push(self.user, self.start + MIN)
        self.out_push = push(self.user, self.start + 30 * MIN)

    def test_drop_marks_window_only(self):
        with mock.patch('ops.alerts.edit_owner_messages') as edit:
            ok, outcome = np.decide(self.p.pk, 'drop', 'tg:1')
        self.assertEqual((ok, outcome), (True, O.OWNER_DROPPED))
        edit.assert_called_once()
        self.assertEqual(edit.call_args.args[0], [[1, 10]])
        for n in (self.in_tg, self.in_alert, self.out_tg, self.in_push, self.out_push):
            n.refresh_from_db()
        self.assertTrue(self.in_tg.is_sent)
        self.assertIsNotNone(self.in_tg.sent_at)
        self.assertEqual(self.in_tg.last_error, f'PERMANENT: отменено владельцем (пауза {self.p.pk})')
        self.assertFalse(self.in_alert.is_sent)
        self.assertFalse(self.out_tg.is_sent)
        self.assertEqual(self.in_push.push_status, Notification.PUSH_SKIPPED)
        self.assertEqual(self.out_push.push_status, Notification.PUSH_PENDING)
        self.assertIsNone(np.queue_filter('tg'))

    def test_send_releases(self):
        ok, outcome = np.decide(self.p.pk, 'send', 'web:boss')
        self.assertEqual((ok, outcome), (True, O.OWNER_SENT))
        self.assertIsNone(np.queue_filter('tg'))
        self.assertIn(self.in_tg.pk, tg_selected())
        self.in_tg.refresh_from_db()
        self.assertEqual(self.in_tg.last_error, '')

    def test_decide_recounts_held_recipients(self):
        np.decide(self.p.pk, 'send', 'web:boss')
        self.p.refresh_from_db()
        self.assertEqual(self.p.held_recipients, 1)
        self.assertEqual(np.decide(self.p.pk, 'drop', 'web:boss'), (False, O.OWNER_SENT))
        self.in_tg.refresh_from_db()
        self.assertFalse(self.in_tg.is_sent)

    def test_decide_bad_input(self):
        self.assertEqual(np.decide(self.p.pk, 'nope', 'x'), (False, 'bad_action'))
        self.assertEqual(np.decide(999999, 'send', 'x'), (False, 'not_found'))

    def test_held_expiry_drop(self):
        NotificationPause.objects.filter(pk=self.p.pk).update(decision_deadline=self.now - MIN)
        with mock.patch('ops.alerts.send_owner', return_value=[]) as send_owner, \
                mock.patch('ops.alerts.edit_owner_messages') as edit:
            np.tick()
        self.p.refresh_from_db()
        self.assertEqual(self.p.outcome, O.EXPIRED_DROPPED)
        send_owner.assert_called_once()
        edit.assert_called_once()
        self.in_tg.refresh_from_db()
        self.assertTrue(self.in_tg.is_sent)
        self.assertTrue(self.in_tg.last_error.startswith('PERMANENT:'))
        self.in_push.refresh_from_db()
        self.assertEqual(self.in_push.push_status, Notification.PUSH_SKIPPED)

    def test_held_expiry_drop_reason_text(self):
        """Ревью FINAL M7: удаление по сроку не подписано «отменено владельцем»."""
        NotificationPause.objects.filter(pk=self.p.pk).update(decision_deadline=self.now - MIN)
        with mock.patch('ops.alerts.send_owner', return_value=[]), \
                mock.patch('ops.alerts.edit_owner_messages'):
            np.tick()
        self.in_tg.refresh_from_db()
        self.assertEqual(self.in_tg.last_error,
                         f'PERMANENT: отменено по сроку решения (пауза {self.p.pk})')

    def test_held_expiry_without_owner_message_sends(self):
        """Ревью FINAL M6: владелец не получил вопрос — по сроку окно отправляется, не удаляется."""
        NotificationPause.objects.filter(pk=self.p.pk).update(
            decision_deadline=self.now - MIN, messages=[])
        with mock.patch('ops.alerts.send_owner', return_value=[]), \
                mock.patch('ops.alerts.edit_owner_messages'):
            np.tick()
        self.p.refresh_from_db()
        self.assertEqual(self.p.outcome, O.AUTO_SENT)
        self.in_tg.refresh_from_db()
        self.assertFalse(self.in_tg.is_sent)
        self.assertEqual(self.in_tg.last_error, '')
        self.in_push.refresh_from_db()
        self.assertEqual(self.in_push.push_status, Notification.PUSH_PENDING)
        self.assertIsNone(np.queue_filter('tg'))
        self.assertIn(self.in_tg.pk, tg_selected())


class HeldUndeliveredTests(Base):
    def test_end_pause_held_undelivered_logs_error(self):
        """Ревью FINAL M6: вопрос владельцу о held-паузе не доставлен — logger.error."""
        start = self.now - 30 * MIN
        p = pause(start, self.now + 30 * MIN)
        for u in make_users(51, 'w'):
            tg(u, start + MIN)
        with mock.patch('ops.alerts.send_owner', return_value=[]), \
                self.assertLogs('ops.notifications_pause', level='ERROR') as logs:
            np.end_pause(p, 'resume')
        p.refresh_from_db()
        self.assertEqual(p.outcome, O.HELD)
        self.assertEqual(p.messages, [])
        self.assertTrue(any(f'#{p.pk}' in line for line in logs.output))


class LimitTests(Base):
    def setUp(self):
        super().setUp()
        self.noon = datetime.datetime(2026, 12, 16, 12, 0, tzinfo=ALMATY)

    def test_pause_limits_per_day(self):
        for bad in (4, 121, 0, True, '10'):
            with self.assertRaises(np.PauseRefused):
                np.start_or_extend(None, bad, 'r', now=self.noon)
        with self.assertRaises(np.PauseRefused):
            np.start_or_extend(None, 10, '', now=self.noon)
        # 120 мин: пауза дожила до срока
        p1 = np.start_or_extend(None, 120, 'first', now=self.noon)
        NotificationPause.objects.filter(pk=p1.pk).update(
            ended_at=p1.until, outcome=O.AUTO_SENT)
        later = self.noon + 3 * 60 * MIN
        with self.assertRaises(np.PauseRefused):  # 120 + 61 > 180
            np.start_or_extend(None, 61, 'second', now=later)
        p2 = np.start_or_extend(None, 60, 'second', now=later)
        NotificationPause.objects.filter(pk=p2.pk).update(ended_at=later + MIN, outcome=O.AUTO_SENT)
        with self.assertRaises(np.PauseRefused):  # третья за сутки
            np.start_or_extend(None, 5, 'third', now=later + 10 * MIN)
        # следующие сутки Алматы — снова можно
        np.start_or_extend(None, 120, 'next day', now=self.noon + datetime.timedelta(days=1))

    def test_extend_within_120(self):
        p = np.start_or_extend(None, 60, 'deploy', sha='abc1234', now=self.noon)
        same = np.start_or_extend(None, 60, 'deploy', now=self.noon + 30 * MIN)
        self.assertEqual(same.pk, p.pk)
        self.assertEqual(same.until, self.noon + 90 * MIN)
        with self.assertRaises(np.PauseRefused):
            np.start_or_extend(None, 60, 'deploy', now=self.noon + 70 * MIN)
        self.assertEqual(NotificationPause.objects.count(), 1)
        same.refresh_from_db()
        self.assertEqual(same.until, self.noon + 90 * MIN)
        np.start_or_extend(None, 50, 'deploy', now=self.noon + 70 * MIN)
        same.refresh_from_db()
        self.assertEqual(same.until, self.noon + 120 * MIN)


class PauseToolTests(ActionBase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch('ops.alerts._bot_api_send', return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_pause_and_resume(self):
        r = self.call('pause_notifications', minutes=30, reason='deploy', sha='abc1234')
        res = r['result']['structuredContent']
        p = NotificationPause.objects.get()
        self.assertEqual(res['id'], p.pk)
        self.assertEqual(p.token, self.token)
        self.assertEqual(p.sha, 'abc1234')
        with mock.patch('ops.mcp.tools_read._health_checks', return_value=[]):
            health = self.call('site_health')['result']['structuredContent']
        self.assertEqual(health['notifications_paused']['reason'], 'deploy')
        self.assertEqual(health['notifications_paused']['outcome'], '')
        res = self.call('resume_notifications')['result']['structuredContent']
        self.assertEqual(res, {'id': p.pk, 'outcome': O.AUTO_SENT, 'held_recipients': 0})
        with mock.patch('ops.mcp.tools_read._health_checks', return_value=[]):
            health = self.call('site_health')['result']['structuredContent']
        self.assertIsNone(health['notifications_paused'])
        self.assertTrue(self.call('resume_notifications')['result']['isError'])

    def test_pause_validation(self):
        for kw in ({'minutes': 4, 'reason': 'r'}, {'minutes': 30, 'reason': ''},
                   {'minutes': 30, 'reason': 'r', 'sha': 'zz'}):
            self.assertTrue(self.call('pause_notifications', **kw)['result']['isError'], kw)
        self.assertFalse(NotificationPause.objects.exists())

    def test_site_health_shows_held(self):
        now = timezone.now()
        held(now - 60 * MIN, now - 50 * MIN)
        with mock.patch('ops.mcp.tools_read._health_checks', return_value=[]):
            health = self.call('site_health')['result']['structuredContent']
        self.assertEqual(health['notifications_paused']['outcome'], O.HELD)
