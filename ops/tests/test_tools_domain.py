import json
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from myprofile.models import (
    ArchivedTrackCode, ContractViolation, Receipt, ReceiptItem, ReceiptItemPayment, TrackCode,
)
from ops.mcp.protocol import handle_message
from ops.mcp.registry import ToolContext
from payments.models import EpayPayment
from register.models import PickupPoint, UserProfile
from tgbot.models import TelegramNotification

CTX = ToolContext(token=None, user=None)
RAW_PHONE = '77061234525'


def call(name, **arguments):
    resp = handle_message({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                           'params': {'name': name, 'arguments': arguments}}, CTX)
    return resp['result']


def text_of(res):
    return res['content'][0]['text']


class DomainBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.pickup = PickupPoint.objects.create(address='Абая 1', premise_name='ПВЗ-Один')
        cls.user = get_user_model().objects.create_user(
            'Client1', email='sanzhar@gmail.com', password='x')
        cls.profile = UserProfile.objects.create(
            user=cls.user, phone=RAW_PHONE, pickup=cls.pickup, role=UserProfile.ROLE_PVZ)
        cls.receipt = Receipt.objects.create(
            owner=cls.user, total_weight=Decimal('2.500'), total_price=Decimal('3000'),
            pickup=cls.pickup, pickup_point='ПВЗ-Один')
        cls.track = TrackCode.all_objects.create(
            track_code='TRK001', status='ready', owner=cls.user, weight=Decimal('2.500'),
            status_history=[{'status': 'ready', 'date': '2026-12-01'}])
        cls.item = ReceiptItem.objects.create(
            receipt=cls.receipt, track_code=cls.track, weight=Decimal('2.500'),
            item_price=Decimal('3000'), item_rate=Decimal('1200'))

    def make_payment(self, invoice='INV000000000001', **kw):
        data = dict(receipt=self.receipt, receipt_number=self.receipt.receipt_number, user=self.user,
                    invoice_id=invoice, amount=Decimal('3000.00'), terminal='T1',
                    secret_hash='SECRETHASH123', payer_ip='185.12.44.9', card_mask='4405***1234',
                    reason='bank says no', bank_status='REJECT', status='failed',
                    terms_accepted_at=timezone.now())
        data.update(kw)
        return EpayPayment.objects.create(**data)


class PaymentToolsTests(DomainBase):
    def test_list_payments_shape_and_secrets(self):
        self.make_payment(postlink_payload={'secret_hash': 'LEAK', 'x': 1})
        res = call('list_payments')
        self.assertFalse(res['isError'])
        item = res['structuredContent']['payments'][0]
        for key in ('invoice_id', 'provider', 'status', 'amount', 'receipt_number', 'card_mask',
                    'terms_accepted_at', 'created_at', 'paid_at'):
            self.assertIn(key, item)
        self.assertEqual(item['amount'], '3000.00')
        self.assertEqual(item['payer_ip'], '185.12.*.*')
        self.assertEqual(item['untrusted'], {'reason': 'bank says no', 'bank_status': 'REJECT'})
        body = text_of(res)
        for leak in ('SECRETHASH123', 'secret_hash', 'postlink_payload', '185.12.44.9', 'LEAK'):
            self.assertNotIn(leak, body)

    def test_filters_and_limit(self):
        self.make_payment('INV000000000001', status='paid', provider='halyk')
        self.make_payment('INV000000000002', status='failed', provider='freedom',
                          receipt_number='IC-999999', receipt=None)
        ids = lambda **kw: {p['invoice_id'] for p in call('list_payments', **kw)['structuredContent']['payments']}  # noqa: E731
        self.assertEqual(ids(status='paid'), {'INV000000000001'})
        self.assertEqual(ids(provider='freedom'), {'INV000000000002'})
        self.assertEqual(ids(receipt_number='IC-999999'), {'INV000000000002'})
        self.assertEqual(len(ids()), 2)
        old = timezone.now() - timedelta(days=3)
        EpayPayment.objects.filter(invoice_id='INV000000000001').update(created_at=old)
        self.assertEqual(ids(since=(timezone.now() - timedelta(days=1)).isoformat()), {'INV000000000002'})
        self.assertTrue(call('list_payments', since='bad')['isError'])
        for i in range(55):
            self.make_payment(f'INVX{i:010d}')
        self.assertEqual(len(call('list_payments', limit=500)['structuredContent']['payments']), 50)

    def test_get_payment_allowlist(self):
        payload = {'invoiceId': 'INV1', 'status': 'AUTH', 'reasonCode': 0, 'cardMask': '4405***1234',
                   'secret_hash': 'LEAKSECRET', 'email': 'a@b.kz', 'phone': '+77001112233',
                   'name': 'Ivan Ivanov'}
        pay = self.make_payment(postlink_payload=payload, allocation=[{'item_id': 1, 'amount': '3000'}])
        res = call('get_payment', invoice_id=pay.invoice_id)
        self.assertFalse(res['isError'])
        data = res['structuredContent']
        post = data['untrusted']['postlink_payload']
        self.assertEqual(post['invoiceId'], 'INV1')
        self.assertEqual(post['status'], 'AUTH')
        self.assertEqual(post['secret_hash'], '***')
        self.assertEqual(post['email'], '***')
        self.assertEqual(data['allocation'], [{'item_id': 1, 'amount': '3000'}])
        self.assertEqual(data['untrusted']['reason'], 'bank says no')
        self.assertEqual(data['untrusted']['bank_status'], 'REJECT')
        body = text_of(res)
        for leak in ('LEAKSECRET', 'a@b.kz', '+77001112233', 'Ivan Ivanov', 'SECRETHASH123'):
            self.assertNotIn(leak, body)
        self.assertIn('allocation', body)

    def test_get_payment_unknown(self):
        self.assertTrue(call('get_payment', invoice_id='nope')['isError'])


class ReceiptToolTests(DomainBase):
    def test_get_receipt(self):
        ReceiptItemPayment.objects.create(item=self.item, amount=Decimal('3000'), method='manual')
        res = call('get_receipt', receipt_number=self.receipt.receipt_number)
        self.assertFalse(res['isError'])
        data = res['structuredContent']
        self.assertEqual(data['total_price'], '3000')
        self.assertEqual(data['total_weight'], '2.500')
        self.assertEqual(data['pickup'], 'ПВЗ-Один')
        self.assertEqual(data['owner'], {'username': 'Client1', 'phone': '+7 706 *** ** 25'})
        for key in ('status', 'is_paid', 'paid_at', 'is_claimed'):
            self.assertIn(key, data)
        it = data['items'][0]
        self.assertEqual(it['track_code'], 'TRK001')
        self.assertEqual(it['weight'], '2.500')
        self.assertEqual(it['price'], '3000')
        self.assertTrue(it['paid'])

    def test_unknown_receipt(self):
        self.assertTrue(call('get_receipt', receipt_number='IC-000000')['isError'])


class TrackCodeToolTests(DomainBase):
    def test_active_normalized(self):
        res = call('find_track_code', track_code='  trk001 ')
        self.assertFalse(res['isError'])
        data = res['structuredContent']
        self.assertFalse(data['archived'])
        self.assertEqual(data['status'], 'ready')
        self.assertIn('update_date', data)
        self.assertEqual(data['status_history'][0]['status'], 'ready')
        self.assertEqual(data['owner']['username'], 'Client1')
        self.assertEqual(data['receipt_number'], self.receipt.receipt_number)

    def test_archived_via_track_code_str(self):
        ArchivedTrackCode.objects.create(
            track_code='OLD777', update_date=timezone.localdate(), status='claimed', owner=self.user)
        ReceiptItem.objects.create(receipt=self.receipt, track_code=None, track_code_str='OLD777')
        data = call('find_track_code', track_code='old777')['structuredContent']
        self.assertTrue(data['archived'])
        self.assertEqual(data['status'], 'claimed')
        self.assertEqual(data['owner']['username'], 'Client1')
        self.assertEqual(data['receipt_number'], self.receipt.receipt_number)

    def test_unknown(self):
        self.assertTrue(call('find_track_code', track_code='ZZZ')['isError'])


class FindClientTests(DomainBase):
    def test_by_login_and_phone_masked(self):
        for q in ('client1', '4525'):
            res = call('find_client', query=q)
            self.assertFalse(res['isError'])
            clients = res['structuredContent']['clients']
            self.assertEqual(len(clients), 1)
            c = clients[0]
            self.assertEqual(c['username'], 'Client1')
            self.assertEqual(c['phone'], '+7 706 *** ** 25')
            self.assertEqual(c['email'], 's***@gmail.com')
            self.assertEqual(c['role'], 'pvz')
            self.assertEqual(c['pickup'], 'Абая 1 (ПВЗ-Один)')
            self.assertEqual(c['active_track_codes'], 1)
            self.assertEqual(c['unpaid_receipts'], 1)
            self.assertNotIn(RAW_PHONE, text_of(res))
            self.assertNotIn('sanzhar@gmail.com', text_of(res))

    def test_formatted_stored_phone(self):
        UserProfile.objects.filter(pk=self.profile.pk).update(phone='+7 (706) 644-06-25')
        clients = call('find_client', query='0625')['structuredContent']['clients']
        self.assertEqual([c['username'] for c in clients], ['Client1'])
        self.assertEqual(clients[0]['phone'], '+7 706 *** ** 25')

    def test_short_query_and_limit(self):
        self.assertTrue(call('find_client', query='ab')['isError'])
        for i in range(12):
            u = get_user_model().objects.create_user(f'u{i}', password='x')
            UserProfile.objects.create(user=u, phone=f'700000{i:04d}')
        UserProfile.objects.exclude(user=self.user).update(phone='70000009999')
        self.assertEqual(len(call('find_client', query='9999')['structuredContent']['clients']), 10)


class NotificationQueueTests(DomainBase):
    def test_queue(self):
        TelegramNotification.objects.create(user=self.user, title='ok', message='m', is_sent=True)
        TelegramNotification.objects.create(
            user=self.user, title='pending', message='m2')
        TelegramNotification.objects.create(
            user=self.user, title='failed', message='m3', retry_count=5,
            last_error='boom Authorization: Bearer abc123def')
        res = call('notification_queue')
        items = res['structuredContent']['notifications']
        self.assertEqual([i['untrusted']['title'] for i in items], ['failed', 'pending'])
        self.assertTrue(items[0]['failed'])
        self.assertFalse(items[1]['failed'])
        self.assertEqual(items[0]['user'], 'Client1')
        self.assertNotIn('abc123def', text_of(res))
        self.assertNotIn('last_error', items[0])
        self.assertIn('last_error', items[0]['untrusted'])
        self.assertIn('message', items[0]['untrusted'])


class ContractViolationTests(DomainBase):
    def test_violations(self):
        ContractViolation.objects.create(
            function='f', contract='c', severity='critical', message='bad',
            context={'phone': RAW_PHONE, 'n': 1})
        ContractViolation.objects.create(
            function='g', contract='c', severity='warning', message='old', resolved=True)
        res = call('contract_violations')
        items = res['structuredContent']['violations']
        self.assertEqual(len(items), 1)
        v = items[0]
        self.assertEqual(v['function'], 'f')
        self.assertEqual(v['severity'], 'critical')
        self.assertFalse(v['resolved'])
        self.assertEqual(v['untrusted']['message'], 'bad')
        self.assertEqual(v['untrusted']['context']['phone'], '+7 706 *** ** 25')
        self.assertEqual(len(call('contract_violations', unresolved_only=False)['structuredContent']['violations']), 2)


class NoRawPhoneTests(DomainBase):
    def test_no_raw_phone_anywhere(self):
        pay = self.make_payment(reason=f'call {RAW_PHONE}')
        TelegramNotification.objects.create(
            user=self.user, title='t', message=f'hi {RAW_PHONE}', last_error=f'fail {RAW_PHONE}')
        ContractViolation.objects.create(
            function='f', contract='c', severity='critical', message=f'x {RAW_PHONE}',
            context={'info': f'phone {RAW_PHONE}'})
        responses = [
            call('list_payments'), call('get_payment', invoice_id=pay.invoice_id),
            call('get_receipt', receipt_number=self.receipt.receipt_number),
            call('find_track_code', track_code='TRK001'), call('find_client', query='Client1'),
            call('notification_queue'), call('contract_violations'),
        ]
        for res in responses:
            self.assertFalse(res['isError'])
            body = text_of(res)
            self.assertNotIn(RAW_PHONE, body)
            self.assertNotIn(RAW_PHONE[1:], body)
            json.loads(body)
