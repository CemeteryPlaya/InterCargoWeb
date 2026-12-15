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
    'get_fix_request', 'notify_owner_plan', 'report_fix_result', 'send_report', 'ignore_error',
    'pause_notifications', 'resume_notifications',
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
                    status='new', terms_accepted_at=timezone.now())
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
        self.assertEqual(data, {'invoice_id': p.invoice_id, 'status_before': 'new',
                                'status_after': 'paid',
                                'untrusted': {'bank_status': 'CHARGE'}})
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

    def test_both_args_rejected(self):
        res = self.call('sync_payment', invoice_id='A', receipt_number='B')
        self.assertTrue(res['result']['isError'])
        self.assertIn('только одно', res['result']['content'][0]['text'])

    def test_bank_error_scrubbed(self):
        p = self.make_payment()
        with mock.patch.dict('os.environ', {'BANK_SECRET': 'supersecretvalue'}), \
                mock.patch('payments.services.sync_payment',
                           side_effect=services.EpayError('bad supersecretvalue ' + 'x' * 500)), \
                mock.patch('payments.providers.is_enabled', return_value=True):
            res = self.call('sync_payment', invoice_id=p.invoice_id)
        text = res['result']['content'][0]['text']
        self.assertTrue(text.startswith('Ответ банка: '))
        self.assertNotIn('supersecretvalue', text)
        self.assertLessEqual(len(text), 320)

    def test_no_args_and_not_found(self):
        self.assertTrue(self.call('sync_payment')['result']['isError'])
        self.assertTrue(self.call('sync_payment', invoice_id='NOPE')['result']['isError'])


class RetryTests(ActionBase):
    def make(self, **kw):
        return TelegramNotification.objects.create(user=self.user, title='t', message='m', **kw)

    def failed(self, **kw):
        return self.make(is_sent=True, sent_at=timezone.now(), retry_count=5,
                         last_error='FAILED: net', **kw)

    def test_failed_reset_and_permanent_untouched(self):
        a = self.failed()
        perm = self.make(is_sent=True, sent_at=timezone.now(), retry_count=5, last_error='PERMANENT: blocked')
        sent_ok = self.make(is_sent=True, sent_at=timezone.now())
        pending = self.make(retry_count=5, last_error='x')
        low = self.make(retry_count=2)
        res = self.call('retry_telegram_notifications')
        self.assertEqual(res['result']['structuredContent'], {'reset': 2, 'skipped': 0})
        for obj in (a, perm, sent_ok, pending, low):
            obj.refresh_from_db()
        for obj in (a, pending):
            self.assertEqual((obj.is_sent, obj.sent_at, obj.retry_count, obj.last_error),
                             (False, None, 0, ''))
        self.assertTrue(perm.is_sent)
        self.assertEqual(perm.last_error, 'PERMANENT: blocked')
        self.assertTrue(sent_ok.is_sent)
        self.assertEqual(low.retry_count, 2)
        self.assertTrue(McpCallLog.objects.filter(tool='retry_telegram_notifications', ok=True).exists())

    def test_ids_only_selected(self):
        a = self.failed()
        b = self.failed()
        perm = self.make(is_sent=True, retry_count=5, last_error='PERMANENT: x')
        res = self.call('retry_telegram_notifications', ids=[a.pk, perm.pk])
        self.assertEqual(res['result']['structuredContent']['reset'], 1)
        b.refresh_from_db()
        perm.refresh_from_db()
        self.assertTrue(b.is_sent)
        self.assertTrue(perm.is_sent)

    def test_period(self):
        old = self.failed()
        TelegramNotification.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - timedelta(hours=48))
        self.failed()
        self.assertEqual(self.call('retry_telegram_notifications')['result']['structuredContent']['reset'], 1)
        res = self.call('retry_telegram_notifications', since_hours=72)
        self.assertEqual(res['result']['structuredContent']['reset'], 1)

    def test_cap_and_skipped(self):
        rows = [TelegramNotification(user=self.user, title='t', message='m', is_sent=True,
                                     retry_count=5, last_error='FAILED: x') for _ in range(203)]
        TelegramNotification.objects.bulk_create(rows)
        res = self.call('retry_telegram_notifications')
        self.assertEqual(res['result']['structuredContent'], {'reset': 200, 'skipped': 3})

    def test_invalid_args(self):
        for kw in ({'since_hours': 0}, {'since_hours': 73}, {'since_hours': True},
                   {'ids': [True]}, {'ids': []}, {'ids': list(range(1, 102))}):
            res = self.call('retry_telegram_notifications', **kw)
            self.assertTrue('error' in res or res['result']['isError'], kw)
            if 'result' in res:
                self.assertNotIn('Внутренняя', res['result']['content'][0]['text'])

    def test_reset_rechecks_condition(self):
        a = self.failed()
        real = TelegramNotification.objects.filter

        def racing(*args, **kw):
            # между выборкой и обновлением строка уже ушла в PERMANENT
            if 'pk__in' in kw and args:
                TelegramNotification.objects.filter(pk=a.pk).update(last_error='PERMANENT: x')
            return real(*args, **kw)

        with mock.patch.object(TelegramNotification.objects, 'filter', side_effect=racing):
            res = self.call('retry_telegram_notifications')
        self.assertEqual(res['result']['structuredContent']['reset'], 0)
        a.refresh_from_db()
        self.assertTrue(a.is_sent)

    def test_read_only_key_refused(self):
        McpToken.objects.filter(pk=self.token.pk).update(allow_actions=False)
        n = self.failed()
        res = self.call('retry_telegram_notifications')
        self.assertTrue(res['result']['isError'])
        n.refresh_from_db()
        self.assertTrue(n.is_sent)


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
        self.assertTrue(self.call('resolve_error', id=0)['result']['isError'])


class ToolsListTests(ActionBase):
    def test_tools_list_complete(self):
        body = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}
        r = self.client.post('/mcp/', data=json.dumps(body), content_type='application/json',
                             HTTP_AUTHORIZATION=f'Bearer {self.raw}')
        names = [t['name'] for t in r.json()['result']['tools']]
        self.assertEqual(len(names), 22)
        self.assertEqual(set(names), EXPECTED_TOOLS)
