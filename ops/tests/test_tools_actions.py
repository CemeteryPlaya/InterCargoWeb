import json
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.utils import timezone

from myprofile.models import Receipt
from ops.models import ErrorEvent, McpCallLog, McpToken
from payments import services
from payments.models import EpayPayment
from register.models import UserProfile
from tgbot.models import TelegramNotification

User = get_user_model()
EXPECTED_TOOLS = {
    'site_health', 'list_errors', 'get_error', 'read_log', 'background_tasks', 'list_payments',
    'get_payment', 'get_receipt', 'find_track_code', 'find_client', 'notification_queue',
    'contract_violations', 'sync_payment', 'retry_telegram_notifications', 'resolve_error',
}


class ActionBase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('boss', password='pw-test-123')
        UserProfile.objects.update_or_create(
            user=self.user, defaults={'role': UserProfile.ROLE_MAIN_ADMIN})
        self.token, raw = McpToken.issue(self.user, 'k', allow_actions=True)
        self.raw = raw
        self.client = Client()

    def call(self, name, **arguments):
        body = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                'params': {'name': name, 'arguments': arguments}}
        r = self.client.post('/mcp/', data=json.dumps(body), content_type='application/json',
                             HTTP_AUTHORIZATION=f'Bearer {self.raw}')
        return r.json()

    def make_payment(self, invoice='INV000000000001', receipt=None, **kw):
        if receipt is None:
            receipt = Receipt.objects.create(
                owner=self.user, total_weight=Decimal('1.000'), total_price=Decimal('1000'))
        data = dict(receipt=receipt, receipt_number=receipt.receipt_number, user=self.user,
                    invoice_id=invoice, amount=Decimal('1000.00'), terminal='T1',
                    status='pending', terms_accepted_at=timezone.now())
        data.update(kw)
        return EpayPayment.objects.create(**data)


class SyncPaymentTests(ActionBase):
    def test_sync_by_invoice(self):
        p = self.make_payment()

        def fake(payment):
            payment.status = 'paid'
            payment.bank_status = 'CHARGE'
            return payment

        with mock.patch('payments.services.sync_payment', side_effect=fake) as m, \
                mock.patch('payments.providers.is_enabled', return_value=True):
            res = self.call('sync_payment', invoice_id=p.invoice_id)
        self.assertEqual(m.call_count, 1)
        self.assertEqual(m.call_args[0][0].pk, p.pk)
        data = res['result']['structuredContent']
        self.assertEqual(data, {'invoice_id': p.invoice_id, 'status_before': 'pending',
                                'status_after': 'paid', 'bank_status': 'CHARGE'})
        self.assertTrue(McpCallLog.objects.filter(tool='sync_payment', ok=True).exists())

    def test_sync_by_receipt_number_uses_latest(self):
        p1 = self.make_payment('INV000000000001')
        p2 = self.make_payment('INV000000000002', receipt=p1.receipt)
        with mock.patch('payments.services.sync_payment', side_effect=lambda p: p) as m, \
                mock.patch('payments.providers.is_enabled', return_value=True):
            res = self.call('sync_payment', receipt_number=p1.receipt_number)
        self.assertEqual(m.call_args[0][0].pk, p2.pk)
        self.assertFalse(res['result']['isError'])

    def test_epay_error(self):
        p = self.make_payment()
        with mock.patch('payments.services.sync_payment', side_effect=services.EpayError('boom')), \
                mock.patch('payments.providers.is_enabled', return_value=True):
            res = self.call('sync_payment', invoice_id=p.invoice_id)
        self.assertTrue(res['result']['isError'])
        self.assertIn('boom', res['result']['content'][0]['text'])
        self.assertTrue(McpCallLog.objects.filter(tool='sync_payment', ok=False).exists())

    def test_provider_disabled(self):
        p = self.make_payment()
        with mock.patch('payments.services.sync_payment') as m, \
                mock.patch('payments.providers.is_enabled', return_value=False):
            res = self.call('sync_payment', invoice_id=p.invoice_id)
        self.assertTrue(res['result']['isError'])
        self.assertIn('эквайринг выключен', res['result']['content'][0]['text'])
        m.assert_not_called()

    def test_no_args_and_not_found(self):
        self.assertTrue(self.call('sync_payment')['result']['isError'])
        self.assertTrue(self.call('sync_payment', invoice_id='NOPE')['result']['isError'])


class RetryTests(ActionBase):
    def make(self, **kw):
        n = TelegramNotification.objects.create(user=self.user, title='t', message='m', **kw)
        return n

    def test_only_unsent_and_ids(self):
        a = self.make(retry_count=5, last_error='x')
        b = self.make(retry_count=5, last_error='y')
        sent = self.make(retry_count=5, is_sent=True, sent_at=timezone.now())
        res = self.call('retry_telegram_notifications', ids=[a.pk, sent.pk])
        self.assertEqual(res['result']['structuredContent'], {'reset': 1})
        for obj in (a, b, sent):
            obj.refresh_from_db()
        self.assertEqual((a.retry_count, a.last_error), (0, ''))
        self.assertEqual(b.retry_count, 5)
        self.assertEqual(sent.retry_count, 5)

    def test_without_ids_failed_in_period(self):
        failed = self.make(retry_count=5)
        low = self.make(retry_count=2)
        old = self.make(retry_count=9)
        TelegramNotification.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - timedelta(hours=48))
        res = self.call('retry_telegram_notifications')
        self.assertEqual(res['result']['structuredContent'], {'reset': 1})
        failed.refresh_from_db()
        low.refresh_from_db()
        old.refresh_from_db()
        self.assertEqual(failed.retry_count, 0)
        self.assertEqual(low.retry_count, 2)
        self.assertEqual(old.retry_count, 9)


class ResolveErrorTests(ActionBase):
    def test_resolve_idempotent(self):
        e = ErrorEvent.objects.create(fingerprint='f' * 40, logger='l', level='ERROR')
        first = self.call('resolve_error', id=e.pk)['result']['structuredContent']
        e.refresh_from_db()
        self.assertIsNotNone(e.resolved_at)
        stamp = e.resolved_at
        second = self.call('resolve_error', id=e.pk)['result']['structuredContent']
        e.refresh_from_db()
        self.assertEqual(e.resolved_at, stamp)
        self.assertEqual(first['id'], second['id'])
        self.assertEqual(first['resolved_at'], second['resolved_at'])
        self.assertEqual(McpCallLog.objects.filter(tool='resolve_error').count(), 2)

    def test_missing(self):
        self.assertTrue(self.call('resolve_error', id=99999)['result']['isError'])


class ToolsListTests(ActionBase):
    def test_tools_list_complete(self):
        body = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}
        r = self.client.post('/mcp/', data=json.dumps(body), content_type='application/json',
                             HTTP_AUTHORIZATION=f'Bearer {self.raw}')
        names = [t['name'] for t in r.json()['result']['tools']]
        self.assertEqual(len(names), 15)
        self.assertEqual(set(names), EXPECTED_TOOLS)
