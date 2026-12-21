"""Умершие push-подписки, сбои сети push-сервисов, неверные email, шум аудита (ошибки прода 12.2026)."""
import smtplib
from datetime import timedelta
from io import StringIO
from unittest import mock

import requests
from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from pywebpush import WebPushException

from myprofile.models import (
    ContractViolation, EmailLog, Notification, Receipt, ReceiptItem, TrackCode, UserPushSubscription,
)
from myprofile.push_queue import send_pending_push
from register.models import EmailVerificationCode, PickupPoint, UserProfile

APPLE = 'https://web.push.apple.com/abc'
GOOGLE = 'https://fcm.googleapis.com/fcm/send/abc'


def _sub(endpoint):
    return {'endpoint': endpoint, 'keys': {'p256dh': 'p', 'auth': 'a'}}


def _response(status):
    response = requests.Response()   # настоящий Response: bool() == False при 4xx/5xx
    response.status_code = status
    return response


@override_settings(WEBPUSH_SETTINGS={'VAPID_PRIVATE_KEY': 'k', 'VAPID_ADMIN_EMAIL': 'a@b.kz'})
class PushFailureTests(TestCase):
    def _user(self, name, endpoint):
        user = User.objects.create_user(username=name)
        UserProfile.objects.create(user=user, phone='')
        UserPushSubscription.objects.create(user=user, subscription_data=_sub(endpoint))
        return user

    def _pending(self, user, age=timedelta(0)):
        n = Notification.objects.create(user=user, message='m', push_status=Notification.PUSH_PENDING)
        if age:
            Notification.objects.filter(pk=n.pk).update(created_at=timezone.now() - age)
        return n

    def _run(self, side_effect):
        with mock.patch('myprofile.views.push_subscribe.webpush', side_effect=side_effect) as sent:
            send_pending_push()
        return sent

    def test_dead_subscription_is_removed_on_410_and_404(self):
        for status in (410, 404):
            with self.subTest(status=status):
                user = self._user(f'GONE{status}', GOOGLE)
                n = self._pending(user)
                self._run(WebPushException('gone', response=_response(status)))
                n.refresh_from_db()
                self.assertFalse(UserPushSubscription.objects.filter(user=user).exists())
                self.assertEqual(n.push_status, Notification.PUSH_SKIPPED)

    def test_other_push_error_keeps_subscription_and_counts_attempt(self):
        user = self._user('ERR500', GOOGLE)
        n = self._pending(user)
        self._run(WebPushException('oops', response=_response(500)))
        n.refresh_from_db()
        self.assertTrue(UserPushSubscription.objects.filter(user=user).exists())
        self.assertEqual((n.push_status, n.push_attempts), (Notification.PUSH_PENDING, 1))

    def test_unreachable_host_does_not_stop_the_queue_or_burn_attempts(self):
        apple = self._pending(self._user('APPLE1', APPLE))
        apple2 = self._pending(self._user('APPLE2', APPLE))
        google = self._pending(self._user('GOOGLE1', GOOGLE))

        def send(subscription_info, **kwargs):
            if 'apple' in subscription_info['endpoint']:
                raise requests.ConnectionError('dns')
        sent = self._run(send)
        for n in (apple, apple2, google):
            n.refresh_from_db()
        self.assertEqual(google.push_status, Notification.PUSH_SENT)
        for n in (apple, apple2):
            self.assertEqual((n.push_status, n.push_attempts), (Notification.PUSH_PENDING, 0))
        self.assertEqual(sent.call_count, 2)   # недоступный хост пробуем один раз за проход

    def test_unreachable_host_gives_up_on_old_notifications(self):
        n = self._pending(self._user('OLD1', APPLE), age=timedelta(hours=2))
        for _ in range(3):
            self._run(requests.ConnectionError('dns'))
        n.refresh_from_db()
        self.assertEqual(n.push_status, Notification.PUSH_FAILED)

    def test_malformed_subscriptions_do_not_stop_the_queue(self):
        bad = []
        for i, data in enumerate((['x'], 'x', None, {}, _sub('https://[bad'), _sub('http://10.0.0.1/x'))):
            user = self._user(f'BAD{i}', GOOGLE)
            UserPushSubscription.objects.filter(user=user).update(subscription_data=data)
            bad.append(self._pending(user))
        good = self._pending(self._user('GOOD', GOOGLE))
        self.assertEqual(self._run(None).call_count, 1)
        good.refresh_from_db()
        self.assertEqual(good.push_status, Notification.PUSH_SENT)
        for n in bad:
            n.refresh_from_db()
            self.assertEqual(n.push_status, Notification.PUSH_SKIPPED)

    def test_one_users_bad_data_does_not_block_others_on_same_host(self):
        for exc in (requests.exceptions.InvalidURL('u'), ValueError('bad key')):
            with self.subTest(exc=type(exc).__name__):
                Notification.objects.all().delete()
                User.objects.all().delete()
                first = self._pending(self._user('FIRST', GOOGLE + '/first'))
                second = self._pending(self._user('SECOND', GOOGLE))

                def send(subscription_info, **kwargs):
                    if subscription_info['endpoint'].endswith('/first'):
                        raise exc
                self._run(send)
                first.refresh_from_db()
                second.refresh_from_db()
                self.assertEqual(first.push_attempts, 1)
                self.assertEqual(second.push_status, Notification.PUSH_SENT)

    def test_only_valid_subscription_is_saved(self):
        user = User.objects.create_user(username='SAVE1')
        client = Client()
        client.force_login(user)

        def post(data):
            return client.post(reverse('save_subscription'), data, content_type='application/json').status_code
        for data in ([1], {}, _sub('http://fcm.googleapis.com/x'), _sub('https://127.0.0.1/x'),
                     _sub('https://localhost/x'), _sub('https://fcm.googleapis.com:81/x'),
                     _sub('https://evil.example/x'), _sub('https://evilpush.apple.com.example/x'),
                     _sub('https://10.0.0.1\\@fcm.googleapis.com/x'),
                     _sub('https://u@fcm.googleapis.com/x'), _sub('https://fcm.googleapis.com/x\n')):
            self.assertEqual(post(data), 400, data)
        self.assertFalse(UserPushSubscription.objects.filter(user=user).exists())
        for endpoint in (GOOGLE, APPLE, 'https://updates.push.services.mozilla.com/wpush/v2/gA-_=',
                         'https://wns2-par02p.notify.windows.com/w/?token=BQ%2b'):
            self.assertEqual(post(_sub(endpoint)), 200, endpoint)

    def test_push_does_not_follow_redirects(self):
        from myprofile.views.push_subscribe import _push_session
        response = _response(302)
        response.headers['location'] = 'http://127.0.0.1/'
        response.url, response._content = GOOGLE, b''
        response.raw = mock.Mock()
        with mock.patch('requests.adapters.HTTPAdapter.send', return_value=response) as send:
            with self.assertRaises(requests.TooManyRedirects):
                _push_session().post(GOOGLE)
        self.assertEqual(send.call_count, 1)


class InvalidEmailTests(TestCase):
    def test_code_is_not_sent_to_malformed_address(self):
        with mock.patch('register.views.email_verify.send_mail_logged') as send:
            resp = Client().post(reverse('email_verify_send'), {'email': 'ivan34gmail.com'})
        self.assertEqual(resp.status_code, 400)
        send.assert_not_called()
        self.assertFalse(EmailVerificationCode.objects.exists())

    def test_refused_address_is_warning_not_error(self):
        from myprofile.email_utils import send_mail_logged
        refused = smtplib.SMTPRecipientsRefused({'x@y.z': (550, b'no')})
        with mock.patch('myprofile.email_utils.EmailMessage.send', side_effect=refused), \
                self.assertLogs('myprofile.email_utils', level='WARNING') as logs:
            send_mail_logged('S', 'B', ['x@y.z'], fail_silently=True)
        self.assertEqual({r.levelname for r in logs.records}, {'WARNING'})
        self.assertTrue(EmailLog.objects.filter(recipient='x@y.z', status='failed').exists())

    def test_profile_rejects_malformed_email(self):
        user = User.objects.create_user(username='MAIL1', password='p', email='ok@mail.kz')
        UserProfile.objects.create(user=user, phone='')
        client = Client()
        client.force_login(user)
        client.post(reverse('update_profile'), {'email': 'ivan34gmail.com', 'first_name': 'Иван'})
        user.refresh_from_db()
        self.assertEqual((user.email, user.first_name), ('ok@mail.kz', ''))


class AuditNoiseTests(TestCase):
    def test_report_does_not_raise_errors_or_repeat_journal_rows(self):
        a = PickupPoint.objects.create(address='ул. А', premise_name='А')
        b = PickupPoint.objects.create(address='ул. Б', premise_name='Б')
        user = User.objects.create_user(username='AUD1')
        UserProfile.objects.create(user=user, pickup=a)
        track = TrackCode.objects.create(track_code='AUD1', status='claimed', owner=user,
                                         weight=1, delivery_pickup=b)
        receipt = Receipt.objects.create(owner=user, pickup_point=str(a), status='claimed',
                                         total_weight=1, created_at=timezone.localdate())
        ReceiptItem.objects.create(receipt=receipt, track_code=track)
        with self.assertNoLogs('myprofile.execution_validator.runtime', level='WARNING'):
            call_command('audit_receipts', stdout=StringIO())
            first = ContractViolation.objects.count()
            call_command('audit_receipts', stdout=StringIO())
        self.assertGreater(first, 0)
        self.assertEqual(ContractViolation.objects.count(), first)
