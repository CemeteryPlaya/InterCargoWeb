"""Оплаты по позициям чека (ReceiptItemPayment) и производный Receipt.is_paid.

Запуск: python manage.py test myprofile.tests.test_item_payments --settings=cargo.settings_test
"""
import datetime
from decimal import Decimal

from django.contrib.auth.models import User
from django.db.models import ProtectedError
from django.test import TestCase

from myprofile.models import GlobalSettings, Receipt, ReceiptItem, ReceiptItemPayment, TrackCode
from myprofile.receipt_money import (
    amount_due, item_due, item_overpaid, item_paid, overpaid, paid_total,
    record_payment, refresh_paid_state, settle_receipt, storno_payments,
)

D = datetime.date(2026, 12, 1)
CARD = ReceiptItemPayment.METHOD_CARD
MANUAL = ReceiptItemPayment.METHOD_MANUAL


class Base(TestCase):
    def setUp(self):
        GlobalSettings.objects.create(price_per_kg=Decimal('2000'))
        self.cli = User.objects.create_user(username='PAY1001')
        self.staff = User.objects.create_user(username='cashier', is_staff=True)

    def track(self, code, weight='2.000', **kw):
        return TrackCode.objects.create(track_code=code, status='delivered', owner=self.cli,
                                        weight=Decimal(weight), delivered_date=D, **kw)

    def receipt(self, **kw):
        return Receipt.objects.create(owner=self.cli, total_weight=0, total_price=0,
                                      price_per_kg=2000, created_at=D, **kw)

    def item(self, receipt, code, price, weight='2.000', **track_kw):
        return ReceiptItem.objects.create(
            receipt=receipt, track_code=self.track(code, weight, **track_kw),
            item_rate=Decimal('2000'), item_price=Decimal(price))

    def finalize(self, receipt):
        items = list(receipt.items.all())
        receipt.total_weight = sum((i.weight for i in items), Decimal('0'))
        receipt.total_price = sum((i.item_price for i in items), Decimal('0'))
        receipt._allow_content_update = True
        receipt.save(update_fields=['total_weight', 'total_price'])
        receipt._allow_content_update = False


class PaidStateTests(Base):
    def test_receipt_unpaid_until_all_items_paid(self):
        r = self.receipt()
        a = self.item(r, 'PA1', 4000)
        b = self.item(r, 'PA2', 2000, weight='1.000')
        self.finalize(r)

        record_payment([(a, Decimal('4000'))], method=CARD, actor=self.cli)
        r.refresh_from_db()
        self.assertEqual(amount_due(r), Decimal('2000'))
        self.assertEqual(paid_total(r), Decimal('4000'))
        self.assertIs(r.is_paid, False)
        self.assertIsNone(r.paid_at)
        self.assertEqual(item_paid(a), Decimal('4000'))
        self.assertEqual(item_due(a), Decimal('0'))
        self.assertEqual(item_due(b), Decimal('2000'))

        record_payment([(b, Decimal('2000'))], method=CARD, actor=self.cli)
        r.refresh_from_db()
        self.assertEqual(amount_due(r), Decimal('0'))
        self.assertIs(r.is_paid, True)
        self.assertIsNotNone(r.paid_at)

    def test_record_payment_skips_zero_amounts(self):
        r = self.receipt()
        a = self.item(r, 'PZ1', 4000)
        created = record_payment([(a, Decimal('0')), (a, Decimal('100'))], method=MANUAL,
                                 actor=self.staff, note='test')
        self.assertEqual(len(created), 1)
        self.assertEqual(ReceiptItemPayment.objects.filter(item=a).count(), 1)
        self.assertEqual(created[0].created_by, self.staff)

    def test_storno_reopens_receipt(self):
        r = self.receipt()
        a = self.item(r, 'PS1', 4000)
        b = self.item(r, 'PS2', 2000, weight='1.000')
        self.finalize(r)
        record_payment([(a, Decimal('4000'))], method=CARD)
        [pay_b] = record_payment([(b, Decimal('2000'))], method=CARD)
        r.refresh_from_db()
        self.assertTrue(r.is_paid)

        [storno] = storno_payments([pay_b], actor=self.staff, note='ошибочная отметка')
        r.refresh_from_db()
        self.assertIs(r.is_paid, False)
        self.assertIsNone(r.paid_at)
        self.assertEqual(storno.amount, Decimal('-2000'))
        self.assertEqual(storno.item_id, b.id)
        self.assertEqual(storno.note, 'ошибочная отметка')
        self.assertTrue(ReceiptItemPayment.objects.filter(pk=pay_b.pk).exists())
        self.assertEqual(amount_due(r), Decimal('2000'))

    def test_storno_twice_is_noop(self):
        r = self.receipt()
        a = self.item(r, 'PW1', 2000, weight='1.000')
        self.finalize(r)
        [pay] = record_payment([(a, Decimal('2000'))], method=CARD)

        first = storno_payments([pay], actor=self.staff, note='возврат')
        second = storno_payments([pay], actor=self.staff, note='возврат')

        self.assertEqual(len(first), 1)
        self.assertEqual(first[0].reverses_id, pay.pk)
        self.assertEqual(second, [])
        self.assertEqual(ReceiptItemPayment.objects.filter(item=a).count(), 2)
        self.assertEqual(item_paid(a), Decimal('0'))
        self.assertEqual(item_due(a), Decimal('2000'))
        self.assertEqual(amount_due(r), Decimal('2000'))

    def test_storno_of_storno_rejected_or_skipped(self):
        r = self.receipt()
        a = self.item(r, 'PX1', 2000, weight='1.000')
        self.finalize(r)
        [pay] = record_payment([(a, Decimal('2000'))], method=CARD)
        [storno] = storno_payments([pay], note='возврат')

        self.assertEqual(storno_payments([storno], note='отмена сторно'), [])
        self.assertEqual(ReceiptItemPayment.objects.filter(item=a).count(), 2)
        self.assertEqual(amount_due(r), Decimal('2000'))

    def test_settle_receipt_pays_remaining_and_refunds_overpaid(self):
        r = self.receipt()
        a = self.item(r, 'PT1', 3500)
        b = self.item(r, 'PT2', 2000, weight='1.000')
        self.finalize(r)
        record_payment([(a, Decimal('4000'))], method=CARD)
        self.assertEqual(overpaid(r), Decimal('500'))
        self.assertEqual(item_overpaid(a), Decimal('500'))

        net = settle_receipt(r, method=ReceiptItemPayment.METHOD_ON_ISSUE, actor=self.staff,
                             refund_overpaid=True)

        self.assertEqual(net, Decimal('1500'))
        on_issue = ReceiptItemPayment.objects.filter(method=ReceiptItemPayment.METHOD_ON_ISSUE)
        self.assertEqual(sorted((p.item_id, p.amount) for p in on_issue),
                         sorted([(b.id, Decimal('2000')), (a.id, Decimal('-500'))]))
        self.assertEqual(amount_due(r), Decimal('0'))
        self.assertEqual(overpaid(r), Decimal('0'))
        r.refresh_from_db()
        self.assertTrue(r.is_paid)

    def test_settle_receipt_default_keeps_overpaid_and_flags_attention(self):
        """Без refund_overpaid переплата не «возвращается» сторно-записью: остаётся
        на позиции, чек — «Требует внимания» с суммой к возврату."""
        r = self.receipt()
        a = self.item(r, 'PV1', 3500)
        b = self.item(r, 'PV2', 2000, weight='1.000')
        self.finalize(r)
        record_payment([(a, Decimal('4000'))], method=CARD)

        net = settle_receipt(r, method=MANUAL, actor=self.staff, note='t')

        self.assertEqual(net, Decimal('2000'))
        self.assertFalse(ReceiptItemPayment.objects.filter(amount__lt=0).exists())
        self.assertEqual(overpaid(r), Decimal('500'))
        self.assertEqual(amount_due(r), Decimal('0'))
        r.refresh_from_db()
        self.assertTrue(r.is_paid)
        self.assertTrue(r.needs_attention)
        self.assertEqual(r.attention_reason, 'Переплата 500 ₸ — вернуть клиенту')
        self.assertIsNotNone(r.attention_at)

    def test_settle_receipt_overpaid_keeps_existing_attention_reason(self):
        """Чек уже «Требует внимания» с причиной (её текст сверяют другие экраны) —
        переплата не затирает причину; флаг остаётся."""
        from myprofile.receipt_money import ATTENTION_PAID_WEIGHT
        for n, reason in enumerate((ATTENTION_PAID_WEIGHT, 'Возвращено со склада ПВЗ')):
            with self.subTest(reason=reason):
                r = self.receipt()
                a = self.item(r, f'PK1{n}', 3500)
                self.finalize(r)
                record_payment([(a, Decimal('4000'))], method=CARD)
                marked_at = datetime.datetime(2026, 1, 2, tzinfo=datetime.timezone.utc)
                Receipt.objects.filter(pk=r.pk).update(
                    needs_attention=True, attention_reason=reason, attention_at=marked_at)
                r.refresh_from_db()

                settle_receipt(r, method=MANUAL, actor=self.staff, note='t')

                r.refresh_from_db()
                self.assertTrue(r.needs_attention)
                self.assertEqual(r.attention_reason, reason)
                self.assertEqual(r.attention_at, marked_at)

    def test_settle_receipt_overpaid_replaces_stale_reason_when_flag_off(self):
        """Флаг снят, а в поле осталась старая причина — ставим причину переплаты."""
        r = self.receipt()
        a = self.item(r, 'PK2', 3500)
        self.finalize(r)
        record_payment([(a, Decimal('4000'))], method=CARD)
        Receipt.objects.filter(pk=r.pk).update(needs_attention=False, attention_reason='старое')
        r.refresh_from_db()

        settle_receipt(r, method=MANUAL, actor=self.staff, note='t')

        r.refresh_from_db()
        self.assertTrue(r.needs_attention)
        self.assertEqual(r.attention_reason, 'Переплата 500 ₸ — вернуть клиенту')

    def test_settle_receipt_never_cash_refunds_mismatched_card(self):
        """Переплата позиции, оплаченной картой из платежа с расхождением (двойное
        списание), наличными не возвращается даже при refund_overpaid=True."""
        from payments.models import EpayPayment
        r = self.receipt()
        a = self.item(r, 'PM1', 2000, weight='1.000')
        b = self.item(r, 'PM2', 1500, weight='1.000')
        self.finalize(r)
        ok = EpayPayment.objects.create(receipt=r, invoice_id='100000000001', amount=Decimal('2000'),
                                        terminal='t', secret_hash='s', status=EpayPayment.STATUS_PAID)
        dup = EpayPayment.objects.create(receipt=r, invoice_id='100000000002', amount=Decimal('2000'),
                                         terminal='t', secret_hash='s', status=EpayPayment.STATUS_PAID,
                                         amount_mismatch=True)
        record_payment([(a, Decimal('2000'))], method=CARD, epay_payment=ok)
        record_payment([(a, Decimal('2000'))], method=CARD, epay_payment=dup)
        # b переплачена наличными при прошлой отметке — её переплату вернуть можно
        record_payment([(b, Decimal('2000'))], method=MANUAL, note='t')

        settle_receipt(r, method=ReceiptItemPayment.METHOD_ON_ISSUE, actor=self.staff,
                       refund_overpaid=True)

        refunds = ReceiptItemPayment.objects.filter(amount__lt=0)
        self.assertEqual([(p.item_id, p.amount) for p in refunds], [(b.id, Decimal('-500'))])
        self.assertEqual(item_overpaid(a), Decimal('2000'))
        r.refresh_from_db()
        self.assertTrue(r.needs_attention)
        self.assertEqual(r.attention_reason, 'Переплата картой — вернуть через банк')

    def test_lock_receipts_in_pk_order(self):
        """Блокировка чеков при записи оплат — по возрастанию pk (без дедлоков)."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        r1, r2 = self.receipt(), self.receipt()
        a1 = self.item(r1, 'PL1', 1000, weight='0.500')
        a2 = self.item(r2, 'PL2', 1000, weight='0.500')
        with CaptureQueriesContext(connection) as ctx:
            record_payment([(a2, Decimal('1000')), (a1, Decimal('1000'))], method=MANUAL, note='t')
        # Запрос блокировки _lock_and_refresh (на sqlite без FOR UPDATE)
        locks = [q['sql'] for q in ctx.captured_queries
                 if q['sql'].startswith('SELECT "myprofile_receipt"."id" AS "pk" FROM "myprofile_receipt" '
                                        'WHERE "myprofile_receipt"."id" IN (')]
        self.assertEqual(len(locks), 1, [q['sql'] for q in ctx.captured_queries])
        self.assertIn('ORDER BY', locks[0])

    def test_free_item_does_not_block_paid(self):
        r = self.receipt()
        self.item(r, 'PF1', 0, rate_override=Decimal('0'))
        paid = self.item(r, 'PF2', 3000, weight='1.500')
        self.finalize(r)
        record_payment([(paid, Decimal('3000'))], method=CARD)
        r.refresh_from_db()
        self.assertTrue(r.is_paid)
        self.assertEqual(amount_due(r), Decimal('0'))

    def test_dibuyer_receipt_untouched_by_refresh(self):
        r = self.receipt(source=Receipt.SOURCE_DIBUYER)
        a = self.item(r, 'PD1', 0)
        record_payment([(a, Decimal('100'))], method=MANUAL, note='x')
        r.refresh_from_db()
        self.assertIs(r.is_paid, False)

        # Отметка партнёра об оплате не сбрасывается пересчётом.
        Receipt.objects.filter(pk=r.pk).update(is_paid=True)
        r.refresh_from_db()
        refresh_paid_state(r)
        r.refresh_from_db()
        self.assertIs(r.is_paid, True)
        self.assertEqual(amount_due(r), Decimal('0'))

    def test_zero_total_cargo_receipt_untouched_by_refresh(self):
        r = self.receipt()
        self.item(r, 'PN1', 0, rate_override=Decimal('0'))
        refresh_paid_state(r)
        r.refresh_from_db()
        self.assertIs(r.is_paid, False)


class ProtectionTests(Base):
    def test_item_with_payment_cannot_be_deleted(self):
        r = self.receipt()
        a = self.item(r, 'PP1', 4000)
        record_payment([(a, Decimal('4000'))], method=CARD)
        with self.assertRaises(ProtectedError):
            a.delete()

    def test_track_delete_keeps_paid_item(self):
        r = self.receipt()
        a = self.item(r, 'PK1', 4000)
        self.item(r, 'PK2', 2000, weight='1.000')
        self.finalize(r)
        [pay] = record_payment([(a, Decimal('4000'))], method=CARD)

        TrackCode.objects.get(track_code='PK1').delete()

        a.refresh_from_db()
        r.refresh_from_db()
        self.assertIsNone(a.track_code)
        self.assertEqual(a.track_code_str, 'PK1')
        self.assertEqual(a.weight, Decimal('2.000'))
        self.assertTrue(ReceiptItemPayment.objects.filter(pk=pay.pk, item=a).exists())
        self.assertEqual(r.total_price, Decimal('6000'))

    def test_track_delete_removes_unpaid_item(self):
        r = self.receipt()
        self.item(r, 'PU1', 4000)
        self.item(r, 'PU2', 2000, weight='1.000')
        self.finalize(r)
        TrackCode.objects.get(track_code='PU1').delete()
        r.refresh_from_db()
        self.assertFalse(ReceiptItem.objects.filter(track_code_str='PU1').exists())
        self.assertEqual(r.total_price, Decimal('2000'))


class PaidItemFrozenTests(Base):
    """Цена оплаченной позиции не меняется ни скидкой, ни правкой веса."""

    def _staff_client(self):
        from register.models import UserProfile
        admin = User.objects.create_superuser('root6', 'root6@example.com', 'p')
        UserProfile.objects.create(user=admin, is_staff=True)
        self.client.login(username='root6', password='p')

    def test_discount_skips_paid_items(self):
        from django.contrib.messages import get_messages
        from django.urls import reverse
        self._staff_client()
        r = self.receipt()
        paid = self.item(r, 'FZ1', 4000)
        unpaid = self.item(r, 'FZ2', 4000)
        self.finalize(r)
        record_payment([(paid, Decimal('4000'))], method=CARD, actor=self.cli)

        resp = self.client.post(reverse('apply_discount'), {
            'user_id': self.cli.id, 'amount_per_kg': '300', 'date': D.isoformat()})

        paid.refresh_from_db(); unpaid.refresh_from_db(); r.refresh_from_db()
        self.assertEqual(paid.item_price, Decimal('4000'))
        self.assertEqual(paid.item_rate, Decimal('2000'))
        self.assertEqual(unpaid.item_price, Decimal('3400'))
        self.assertEqual(r.total_price, Decimal('7400'))
        texts = [str(m) for m in get_messages(resp.wsgi_request)]
        self.assertTrue(any(r.receipt_number in t and 'оплач' in t.lower() for t in texts), texts)

    def test_weight_change_on_paid_item_keeps_price(self):
        from myprofile.receipt_money import ATTENTION_PAID_WEIGHT
        r = self.receipt()
        a = self.item(r, 'FZ3', 4000)
        self.finalize(r)
        record_payment([(a, Decimal('4000'))], method=CARD, actor=self.cli)

        track = a.track_code
        track.weight = Decimal('3.000')
        track.save()

        a.refresh_from_db(); r.refresh_from_db()
        self.assertEqual(a.weight, Decimal('3.000'))
        self.assertEqual(a.item_price, Decimal('4000'))
        self.assertEqual(r.total_price, Decimal('4000'))
        self.assertEqual(r.total_weight, Decimal('3.000'))
        self.assertTrue(r.needs_attention)
        self.assertEqual(r.attention_reason, ATTENTION_PAID_WEIGHT)
        self.assertIsNotNone(r.attention_at)

    def test_weight_change_on_unpaid_item_reprices(self):
        r = self.receipt()
        a = self.item(r, 'FZ4', 4000)
        self.finalize(r)

        track = a.track_code
        track.weight = Decimal('3.000')
        track.save()

        a.refresh_from_db(); r.refresh_from_db()
        self.assertEqual(a.item_price, Decimal('6000'))
        self.assertEqual(r.total_price, Decimal('6000'))
        self.assertFalse(r.needs_attention)


# ── Выдача: оплата «при выдаче» вместо прямого is_paid=True (задача 8) ─────

ON_ISSUE = ReceiptItemPayment.METHOD_ON_ISSUE


class IssuePaymentTests(Base):
    def issuable(self, **kw):
        return self.receipt(status='accepted_pvz', **kw)

    def test_issue_records_on_issue_payment_for_unpaid_items(self):
        from myprofile.receipt_lifecycle import issue_to_client
        r = self.issuable()
        a = self.item(r, 'IS1', 4000)
        b = self.item(r, 'IS2', 2000, weight='1.000')
        self.finalize(r)
        record_payment([(a, Decimal('1000'))], method=CARD)

        issue_to_client([r], self.staff)

        r.refresh_from_db()
        on_issue = ReceiptItemPayment.objects.filter(method=ON_ISSUE)
        self.assertEqual(sorted((p.item_id, p.amount) for p in on_issue),
                         sorted([(a.id, Decimal('3000')), (b.id, Decimal('2000'))]))
        self.assertTrue(all(p.created_by_id == self.staff.id for p in on_issue))
        self.assertEqual(r.status, 'claimed')
        self.assertTrue(r.is_claimed)
        self.assertIsNotNone(r.claimed_at)
        self.assertTrue(r.is_paid)
        self.assertEqual(amount_due(r), Decimal('0'))

    def test_issue_after_card_payment_collects_nothing(self):
        from myprofile.receipt_lifecycle import issue_to_client
        r = self.issuable()
        a = self.item(r, 'IC1', 4000)
        self.finalize(r)
        record_payment([(a, Decimal('4000'))], method=CARD)

        issue_to_client([r], self.staff)

        r.refresh_from_db()
        self.assertFalse(ReceiptItemPayment.objects.filter(method=ON_ISSUE).exists())
        self.assertTrue(r.is_paid)
        self.assertEqual(r.status, 'claimed')

    def test_issue_keeps_overpaid_by_default_and_flags_attention(self):
        """Выдача не с экрана пакета (склад, курьер, сервис): переплату оператор не
        видит — сторно «возврат наличными» не пишется, чек «Требует внимания»."""
        from myprofile.receipt_lifecycle import force_issue, issue_to_client
        r = self.issuable()
        a = self.item(r, 'IK1', 4000)
        self.finalize(r)
        record_payment([(a, Decimal('4000'))], method=CARD)
        ReceiptItem.objects.filter(pk=a.pk).update(item_price=Decimal('3500'))
        r2 = self.receipt(status='pending')
        a2 = self.item(r2, 'IK2', 4000)
        self.finalize(r2)
        record_payment([(a2, Decimal('4000'))], method=CARD)
        ReceiptItem.objects.filter(pk=a2.pk).update(item_price=Decimal('3000'))

        issue_to_client([r], self.staff)
        force_issue([r2], self.staff)

        self.assertFalse(ReceiptItemPayment.objects.filter(method=ON_ISSUE).exists())
        for receipt, over in ((r, 500), (r2, 1000)):
            receipt.refresh_from_db()
            self.assertEqual(receipt.status, 'claimed')
            self.assertEqual(overpaid(receipt), Decimal(over))
            self.assertTrue(receipt.needs_attention)
            self.assertEqual(receipt.attention_reason, f'Переплата {over} ₸ — вернуть клиенту')

    def test_issue_refunds_overpaid_item(self):
        from myprofile.receipt_lifecycle import issue_to_client
        r = self.issuable()
        a = self.item(r, 'IR1', 4000)
        self.finalize(r)
        record_payment([(a, Decimal('4000'))], method=CARD)
        # Цену оплаченной позиции снизили через админку
        ReceiptItem.objects.filter(pk=a.pk).update(item_price=Decimal('3500'))
        self.assertEqual(overpaid(r), Decimal('500'))

        issue_to_client([r], self.staff, refund_overpaid=True)

        refund = ReceiptItemPayment.objects.get(method=ON_ISSUE)
        self.assertEqual((refund.item_id, refund.amount), (a.id, Decimal('-500')))
        self.assertEqual(overpaid(r), Decimal('0'))
        self.assertEqual(amount_due(r), Decimal('0'))
        r.refresh_from_db()
        self.assertTrue(r.is_paid)

    def test_issue_rejects_bad_transition_without_payments(self):
        from myprofile.receipt_lifecycle import ReceiptLifecycleError, issue_to_client
        r = self.receipt(status='pending')
        self.item(r, 'IB1', 4000)
        self.finalize(r)

        with self.assertRaises(ReceiptLifecycleError):
            issue_to_client([r], self.staff)

        self.assertFalse(ReceiptItemPayment.objects.exists())
        r.refresh_from_db()
        self.assertEqual(r.status, 'pending')
        self.assertFalse(r.is_paid)

    def test_force_issue_settles_without_transition_check(self):
        from myprofile.receipt_lifecycle import force_issue
        r = self.receipt(status='pending')
        a = self.item(r, 'IF1', 4000)
        self.finalize(r)

        self.assertIsNone(force_issue([r], self.staff))

        r.refresh_from_db()
        self.assertEqual(r.status, 'claimed')
        self.assertTrue(r.is_claimed)
        self.assertTrue(r.is_paid)
        p = ReceiptItemPayment.objects.get()
        self.assertEqual((p.item_id, p.amount, p.method), (a.id, Decimal('4000'), ON_ISSUE))

    def test_issue_free_receipt_still_marked_paid(self):
        from myprofile.receipt_lifecycle import issue_to_client
        r = self.issuable()
        self.item(r, 'IZ1', 0, rate_override=Decimal('0'))

        issue_to_client([r], self.staff)

        r.refresh_from_db()
        self.assertTrue(r.is_paid)
        self.assertIsNotNone(r.paid_at)
        self.assertFalse(ReceiptItemPayment.objects.exists())

    def test_issue_dibuyer_receipt_marked_paid_without_payments(self):
        """Di.Buyer: выдача (после отметки партнёра) ставит is_paid=True, как раньше,
        но записей оплат Inter Cargo не создаёт."""
        from myprofile.receipt_lifecycle import force_issue, issue_to_client
        r = self.issuable(source=Receipt.SOURCE_DIBUYER)
        self.item(r, 'ID1', 4000)
        r2 = self.receipt(status='pending', source=Receipt.SOURCE_DIBUYER)
        self.item(r2, 'ID3', 4000)

        issue_to_client([r], self.staff)
        force_issue([r2], self.staff)

        for receipt in (r, r2):
            receipt.refresh_from_db()
            self.assertEqual(receipt.status, 'claimed')
            self.assertTrue(receipt.is_claimed)
            self.assertTrue(receipt.is_paid)
            self.assertIsNotNone(receipt.paid_at)
        self.assertFalse(ReceiptItemPayment.objects.exists())

    def test_issue_processes_receipts_in_pk_order(self):
        """Блокировки при выдаче берутся по возрастанию pk (без дедлоков)."""
        from unittest import mock
        from myprofile import receipt_money
        from myprofile.receipt_lifecycle import issue_to_client
        r1, r2 = self.issuable(), self.issuable()
        self.item(r1, 'IO1', 1000)
        self.item(r2, 'IO2', 1000)
        seen = []
        real = receipt_money.settle_receipt

        def spy(receipt, **kw):
            seen.append(receipt.pk)
            return real(receipt, **kw)

        with mock.patch.object(receipt_money, 'settle_receipt', side_effect=spy):
            issue_to_client([r2, r1], self.staff)

        self.assertEqual(seen, [r1.pk, r2.pk])

    def test_settle_receipt_ignores_dibuyer_receipt(self):
        r = self.receipt(source=Receipt.SOURCE_DIBUYER)
        self.item(r, 'ID2', 4000)

        self.assertEqual(settle_receipt(r, method=ON_ISSUE, actor=self.staff), Decimal('0'))
        self.assertFalse(ReceiptItemPayment.objects.exists())


class ServiceMarkClaimedTests(Base):
    def test_mark_claimed_records_on_issue_payment(self):
        from django.urls import reverse
        from register.models import UserProfile
        UserProfile.objects.create(user=self.staff, phone='9', is_staff=True)
        self.staff.set_password('p')
        self.staff.save()
        r = self.receipt(status='accepted_pvz')
        a = self.item(r, 'SM1', 4000)
        self.finalize(r)
        TrackCode.objects.filter(pk=a.track_code_id).update(status='claimed')

        self.client.login(username='cashier', password='p')
        self.client.post(reverse('service_mark_claimed'))

        r.refresh_from_db()
        self.assertTrue(r.is_claimed)
        self.assertEqual(r.status, 'claimed')
        self.assertTrue(r.is_paid)
        p = ReceiptItemPayment.objects.get()
        self.assertEqual((p.item_id, p.amount, p.method), (a.id, Decimal('4000'), ON_ISSUE))
