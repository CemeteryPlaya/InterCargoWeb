"""Онлайн-оплата по позициям: раскладка платежа, доступность оплаты по статусу
чека, повторные попытки и возвраты (Halyk ePay и Freedom Pay — общий путь)."""
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from myprofile.models import Notification, Receipt, ReceiptItem, ReceiptItemPayment
from myprofile.receipt_money import amount_due, item_paid, overpaid, record_payment
from payments import freedom, services
from payments.models import EpayPayment
from payments.providers import FREEDOM
from payments.tests import TOKEN, bank_status
from payments.tests_freedom import BOTH, SECRET, paid_status

CARD = ReceiptItemPayment.METHOD_CARD
MANUAL = ReceiptItemPayment.METHOD_MANUAL


@override_settings(**BOTH)
class AllocationBase(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user('ALLOC0001', password='pw')
        self.client.login(username='ALLOC0001', password='pw')
        self.receipt = self.make_receipt()
        self.a = self.make_item(self.receipt, 'AL1', '3000', '1.500')
        self.b = self.make_item(self.receipt, 'AL2', '2000', '1.000')
        self.set_status(self.receipt, 'in_delivery')

    def make_receipt(self):
        return Receipt.objects.create(owner=self.user, total_weight=Decimal('2.500'),
                                      total_price=Decimal('5000'), price_per_kg=Decimal('2000'))

    def make_item(self, receipt, code, price, weight):
        return ReceiptItem.objects.create(receipt=receipt, track_code_str=code, weight=Decimal(weight),
                                          item_price=Decimal(price), item_rate=Decimal('2000'))

    def set_status(self, receipt, status):
        # Через queryset — без побочных эффектов жизненного цикла чека.
        Receipt.objects.filter(pk=receipt.pk).update(status=status)
        receipt.refresh_from_db()

    def card_rows(self):
        return ReceiptItemPayment.objects.filter(method=CARD)

    def halyk_sync(self, payment, status_name, amount=None):
        amount = payment.amount if amount is None else amount
        with mock.patch.object(services, '_post_form', return_value=TOKEN), \
             mock.patch.object(services, '_get_json',
                               return_value=bank_status(status_name, amount, payment.invoice_id)):
            return services.sync_payment(payment)


class OnlinePayableStatusTest(AllocationBase):
    def test_blocked_while_pending(self):
        self.set_status(self.receipt, 'pending')
        self.assertEqual(services.card_payment_blocker(self.receipt),
                         'Оплата станет доступна после отправки чека на ПВЗ.')
        with mock.patch.object(services, '_post_form', return_value=TOKEN) as post:
            resp = self.client.post(reverse('epay_pay_receipt', args=[self.receipt.pk]), {'accept_terms': '1', 'provider': 'halyk'})
        self.assertRedirects(resp, reverse('payment_choose', args=[self.receipt.pk]), fetch_redirect_response=False)
        post.assert_not_called()
        self.assertFalse(EpayPayment.objects.exists())

    def test_allowed_in_delivery(self):
        for status in services.ONLINE_PAYABLE_STATUSES:
            self.set_status(self.receipt, status)
            self.assertIsNone(services.card_payment_blocker(self.receipt), status)
        self.assertEqual(services.ONLINE_PAYABLE_STATUSES, ('in_delivery', 'delivered_pvz', 'accepted_pvz'))

    def test_blocked_when_claimed(self):
        self.set_status(self.receipt, 'claimed')
        self.assertEqual(services.card_payment_blocker(self.receipt), 'Чек уже выдан.')

    def test_blocked_when_nothing_due(self):
        record_payment([(self.a, Decimal('3000')), (self.b, Decimal('2000'))], method=MANUAL, note='t')
        self.receipt.refresh_from_db()
        self.assertIn('уже оплачен', services.card_payment_blocker(self.receipt))

    def test_amount_is_amount_due(self):
        record_payment([(self.a, Decimal('3000'))], method=MANUAL, note='t')
        self.assertEqual(services.receipt_amount(self.receipt), Decimal('2000.00'))


class AllocationTest(AllocationBase):
    def test_create_payment_snapshots_allocation(self):
        record_payment([(self.a, Decimal('1000'))], method=MANUAL, note='t')
        payment = services.create_payment(self.receipt, self.user)
        self.assertEqual(payment.amount, Decimal('4000'))
        self.assertEqual(payment.allocation, [
            {'item_id': self.a.id, 'amount': '2000'},
            {'item_id': self.b.id, 'amount': '2000'},
        ])
        record_payment([(self.a, Decimal('2000'))], method=MANUAL, note='t')
        payment = services.create_payment(self.receipt, self.user)
        self.assertEqual(payment.allocation, [{'item_id': self.b.id, 'amount': '2000'}])
        self.assertEqual(payment.amount, Decimal('2000'))

    def test_payment_allocates_to_items(self):
        payment = services.create_payment(self.receipt, self.user)
        payment = self.halyk_sync(payment, 'CHARGE')
        self.assertEqual(payment.status, EpayPayment.STATUS_PAID)
        self.assertFalse(payment.amount_mismatch)
        rows = self.card_rows()
        self.assertEqual(rows.count(), 2)
        self.assertEqual({(r.item_id, r.amount) for r in rows},
                         {(self.a.id, Decimal('3000')), (self.b.id, Decimal('2000'))})
        self.assertTrue(all(r.epay_payment_id == payment.pk for r in rows))
        self.receipt.refresh_from_db()
        self.assertTrue(self.receipt.is_paid)
        self.assertIsNotNone(self.receipt.paid_at)
        self.assertEqual(amount_due(self.receipt), 0)
        self.assertTrue(Notification.objects.filter(user=self.user).exists())

    def test_mark_paid_idempotent(self):
        payment = services.create_payment(self.receipt, self.user)
        services.mark_paid(payment, {'statusName': 'CHARGE'})
        services.mark_paid(payment, {'statusName': 'CHARGE'})
        self.assertEqual(self.card_rows().count(), 2)
        # Раскладка уже записана, а статус платежа затёрт (не «оплачен») — повтор
        # не пишет раскладку снова, но возвращает платёж в «Оплачен».
        EpayPayment.objects.filter(pk=payment.pk).update(status=EpayPayment.STATUS_NEW, paid_at=None)
        healed = services.mark_paid(payment, {'statusName': 'CHARGE'})
        self.assertEqual(self.card_rows().count(), 2)
        self.assertEqual(Notification.objects.filter(user=self.user).count(), 1)
        self.assertEqual(healed.status, EpayPayment.STATUS_PAID)
        payment.refresh_from_db()
        self.assertEqual(payment.status, EpayPayment.STATUS_PAID)
        self.assertIsNotNone(payment.paid_at)

    def test_mark_paid_heal_keeps_amount_mismatch(self):
        first = services.create_payment(self.receipt, self.user)
        second = services.create_payment(self.receipt, self.user)
        first = services.mark_paid(first, {'statusName': 'CHARGE'})
        second = services.mark_paid(second, {'statusName': 'CHARGE'})
        self.assertTrue(second.amount_mismatch)
        EpayPayment.objects.filter(pk=second.pk).update(status=EpayPayment.STATUS_FAILED)
        healed = services.mark_paid(second, {'statusName': 'CHARGE'})
        self.assertEqual(healed.status, EpayPayment.STATUS_PAID)
        self.assertTrue(healed.amount_mismatch)
        self.assertEqual(self.card_rows().count(), 4)
        self.assertFalse(EpayPayment.objects.get(pk=first.pk).amount_mismatch)

    def test_item_moved_before_bank_confirms(self):
        payment = services.create_payment(self.receipt, self.user)
        other = self.make_receipt()
        self.set_status(other, 'in_delivery')
        ReceiptItem.objects.filter(pk=self.b.pk).update(receipt=other)
        payment = services.mark_paid(payment, {'statusName': 'CHARGE'})
        self.assertFalse(payment.amount_mismatch)
        self.assertEqual(item_paid(ReceiptItem.objects.get(pk=self.b.pk)), Decimal('2000'))
        self.assertEqual(self.card_rows().get(item_id=self.b.pk).item.receipt_id, other.pk)
        self.receipt.refresh_from_db()
        other.refresh_from_db()
        self.assertTrue(self.receipt.is_paid)
        self.assertTrue(other.is_paid)

    def test_deleted_item_flags_mismatch(self):
        payment = services.create_payment(self.receipt, self.user)
        self.b.delete()
        payment = services.mark_paid(payment, {'statusName': 'CHARGE'})
        self.assertEqual(payment.status, EpayPayment.STATUS_PAID)
        self.assertTrue(payment.amount_mismatch)
        self.assertFalse(self.card_rows().exists())
        self.receipt.refresh_from_db()
        self.assertFalse(self.receipt.is_paid)
        self.assertFalse(Notification.objects.filter(user=self.user).exists())

    def test_allocation_sum_differs_from_amount_flags_mismatch(self):
        payment = services.create_payment(self.receipt, self.user)
        EpayPayment.objects.filter(pk=payment.pk).update(amount=Decimal('4000'))
        payment = services.mark_paid(payment, {'statusName': 'CHARGE'})
        self.assertTrue(payment.amount_mismatch)
        self.assertFalse(self.card_rows().exists())

    def test_double_charge_flags_mismatch(self):
        first = services.create_payment(self.receipt, self.user)
        second = services.create_payment(self.receipt, self.user)
        first = services.mark_paid(first, {'statusName': 'CHARGE'})
        second = services.mark_paid(second, {'statusName': 'CHARGE'})
        self.assertFalse(first.amount_mismatch)
        self.assertTrue(second.amount_mismatch)
        self.assertEqual(self.card_rows().count(), 4)
        self.assertEqual(overpaid(self.receipt), Decimal('5000'))
        self.receipt.refresh_from_db()
        self.assertTrue(self.receipt.is_paid)


class RefundTest(AllocationBase):
    def paid(self):
        payment = services.create_payment(self.receipt, self.user)
        return services.mark_paid(payment, {'statusName': 'CHARGE'})

    def test_refund_creates_storno_and_attention_for_claimed(self):
        payment = self.paid()
        self.set_status(self.receipt, 'claimed')
        payment = self.halyk_sync(payment, 'REFUND')
        self.assertEqual(payment.status, EpayPayment.STATUS_REFUNDED)
        storno = ReceiptItemPayment.objects.filter(amount__lt=0)
        self.assertEqual(storno.count(), 2)
        self.assertEqual({(r.item_id, r.amount) for r in storno},
                         {(self.a.id, Decimal('-3000')), (self.b.id, Decimal('-2000'))})
        self.assertTrue(all(r.reverses_id and r.note == 'Возврат по карте' for r in storno))
        self.receipt.refresh_from_db()
        self.assertFalse(self.receipt.is_paid)
        self.assertTrue(self.receipt.needs_attention)
        self.assertEqual(self.receipt.attention_reason, 'Возврат по карте')
        self.assertIsNotNone(self.receipt.attention_at)

    def test_refund_before_issue_no_attention(self):
        payment = self.paid()
        self.halyk_sync(payment, 'REFUND')
        self.receipt.refresh_from_db()
        self.assertFalse(self.receipt.is_paid)
        self.assertFalse(self.receipt.needs_attention)
        self.assertEqual(amount_due(self.receipt), Decimal('5000'))

    def test_refund_is_idempotent(self):
        payment = self.paid()
        services._set_refunded(payment, {'statusName': 'REFUND'})
        services._set_refunded(payment, {'statusName': 'REFUND'})
        self.assertEqual(ReceiptItemPayment.objects.filter(amount__lt=0).count(), 2)
        self.assertEqual(paid_sum(self.receipt), Decimal('0'))

    def test_refunded_payment_not_paid_again(self):
        """Колбэк об оплате после возврата не раскладывает платёж повторно."""
        payment = self.paid()
        services._set_refunded(payment, {'statusName': 'REFUND'})
        services.mark_paid(payment, {'statusName': 'success'})
        self.assertEqual(ReceiptItemPayment.objects.count(), 4)
        self.assertEqual(EpayPayment.objects.get().status, EpayPayment.STATUS_REFUNDED)

    def test_late_success_does_not_flip_refunded_payment(self):
        """Возвращённый платёж без раскладки (например, с расхождением) запоздалый
        колбэк об успехе не переводит обратно в «Оплачен»."""
        payment = services.create_payment(self.receipt, self.user)
        EpayPayment.objects.filter(pk=payment.pk).update(status=EpayPayment.STATUS_REFUNDED)
        payment = services.mark_paid(payment, {'statusName': 'success'})
        self.assertEqual(payment.status, EpayPayment.STATUS_REFUNDED)
        self.assertEqual(EpayPayment.objects.get().status, EpayPayment.STATUS_REFUNDED)
        self.assertFalse(ReceiptItemPayment.objects.exists())

    def test_freedom_callback_after_refund_keeps_refunded(self):
        payment = services.create_payment(self.receipt, self.user, provider=FREEDOM)
        EpayPayment.objects.filter(pk=payment.pk).update(status=EpayPayment.STATUS_REFUNDED)
        params = {'pg_order_id': payment.invoice_id, 'pg_payment_id': '987654', 'pg_amount': '5000',
                  'pg_currency': 'KZT', 'pg_result': '1', 'pg_testing_mode': '1', 'pg_salt': 's1'}
        params['pg_sig'] = freedom.sign('result', params, SECRET)
        resp = self.client.post(reverse('freedom_result'), params)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(EpayPayment.objects.get().status, EpayPayment.STATUS_REFUNDED)
        self.assertFalse(ReceiptItemPayment.objects.exists())
        self.receipt.refresh_from_db()
        self.assertFalse(self.receipt.is_paid)


def paid_sum(receipt):
    return sum((item_paid(i) for i in receipt.items.all()), Decimal('0'))


class FreedomAllocationTest(AllocationBase):
    """Freedom Pay идёт через тот же mark_paid/_set_refunded."""

    def test_freedom_payment_allocates_and_refund_stornos(self):
        payment = services.create_payment(self.receipt, self.user, provider=FREEDOM)
        payment.bank_transaction_id = '987654'
        payment.save(update_fields=['bank_transaction_id'])
        with mock.patch.object(freedom, '_http_post', return_value=paid_status()):
            payment = services.sync_payment(payment)
        self.assertEqual(payment.status, EpayPayment.STATUS_PAID)
        self.assertEqual(self.card_rows().filter(epay_payment=payment).count(), 2)
        self.receipt.refresh_from_db()
        self.assertTrue(self.receipt.is_paid)

        with mock.patch.object(freedom, '_http_post', return_value=paid_status(pg_refund_amount='-5000')):
            services.sync_payment(payment)
        self.assertEqual(ReceiptItemPayment.objects.filter(amount__lt=0).count(), 2)
        self.receipt.refresh_from_db()
        self.assertFalse(self.receipt.is_paid)


class RetryAttemptTest(AllocationBase):
    """Новая попытка оплаты не создаётся, пока банк держит деньги прошлой."""

    def post_pay(self, status_name):
        with mock.patch.object(services, '_post_form', return_value=TOKEN) as post, \
             mock.patch.object(services, '_get_json',
                               return_value=bank_status(status_name, Decimal('5000'))):
            resp = self.client.post(reverse('epay_pay_receipt', args=[self.receipt.pk]), {'accept_terms': '1', 'provider': 'halyk'})
        return resp, post

    def messages(self, resp):
        return [str(m) for m in get_messages(resp.wsgi_request)]

    def test_authorized_attempt_blocks_new_one(self):
        open_attempt = services.create_payment(self.receipt, self.user, provider=FREEDOM)
        open_attempt.bank_transaction_id = '987654'
        open_attempt.save(update_fields=['bank_transaction_id'])
        # Деньги заблокированы — блокируем и после ABANDONED_AFTER.
        self.age(open_attempt, services.ABANDONED_AFTER + timedelta(minutes=1))
        with mock.patch.object(freedom, '_http_post', return_value=paid_status(pg_captured='0')), \
             mock.patch.object(services, '_post_form', return_value=TOKEN) as post:
            resp = self.client.post(reverse('epay_pay_receipt', args=[self.receipt.pk]), {'accept_terms': '1', 'provider': 'halyk'})
        self.assertRedirects(resp, reverse('payment_choose', args=[self.receipt.pk]), fetch_redirect_response=False)
        post.assert_not_called()
        self.assertEqual(EpayPayment.objects.count(), 1)
        self.assertIn('Предыдущая оплата ещё обрабатывается банком.', self.messages(resp))

    def test_attempt_paid_meanwhile_reported(self):
        open_attempt = services.create_payment(self.receipt, self.user)
        resp, _post = self.post_pay('CHARGE')
        self.assertRedirects(resp, reverse('payment_choose', args=[self.receipt.pk]), fetch_redirect_response=False)
        self.assertEqual(EpayPayment.objects.count(), 1)
        open_attempt.refresh_from_db()
        self.assertEqual(open_attempt.status, EpayPayment.STATUS_PAID)
        self.assertIn('Чек уже оплачен.', self.messages(resp))
        self.receipt.refresh_from_db()
        self.assertTrue(self.receipt.is_paid)

    NOT_FOUND = {'resultCode': '101', 'resultMessage': 'not found'}

    def age(self, payment, delta):
        EpayPayment.objects.filter(pk=payment.pk).update(created_at=timezone.now() - delta)

    def post_with_status(self, get_json):
        mock_kw = {'side_effect': get_json} if isinstance(get_json, Exception) else {'return_value': get_json}
        with mock.patch.object(services, '_post_form', return_value=TOKEN), \
             mock.patch.object(services, '_get_json', **mock_kw):
            return self.client.post(reverse('epay_pay_receipt', args=[self.receipt.pk]), {'accept_terms': '1', 'provider': 'halyk'})

    def assert_blocked(self, resp):
        self.assertRedirects(resp, reverse('payment_choose', args=[self.receipt.pk]), fetch_redirect_response=False)
        self.assertEqual(EpayPayment.objects.count(), 1)
        self.assertIn('Предыдущая оплата ещё обрабатывается банком.', self.messages(resp))

    def test_young_attempt_unseen_by_bank_blocks_retry(self):
        """Клиент может быть на платёжной странице — вторую попытку не начинаем."""
        services.create_payment(self.receipt, self.user)
        self.assert_blocked(self.post_with_status(self.NOT_FOUND))

    def test_attempt_older_than_abandoned_after_allows_retry(self):
        attempt = services.create_payment(self.receipt, self.user)
        self.age(attempt, services.ABANDONED_AFTER + timedelta(minutes=1))
        resp = self.post_with_status(self.NOT_FOUND)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(EpayPayment.objects.count(), 2)

    def test_attempt_failed_in_bank_allows_retry(self):
        attempt = services.create_payment(self.receipt, self.user)
        resp = self.post_with_status(bank_status('FAILED', Decimal('5000'), attempt.invoice_id))
        self.assertEqual(resp.status_code, 200)
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, EpayPayment.STATUS_FAILED)
        self.assertEqual(EpayPayment.objects.count(), 2)

    def test_bank_unreachable_for_young_attempt_blocks_retry(self):
        services.create_payment(self.receipt, self.user)
        self.assert_blocked(self.post_with_status(services.EpayError('down')))

    def test_bank_unreachable_for_old_attempt_allows_retry(self):
        attempt = services.create_payment(self.receipt, self.user)
        self.age(attempt, services.ABANDONED_AFTER + timedelta(minutes=1))
        resp = self.post_with_status(services.EpayError('down'))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(EpayPayment.objects.count(), 2)

    def test_settle_open_attempts_returns_none_without_attempts(self):
        self.assertIsNone(services.settle_open_attempts(self.receipt))


class StaleCopyRaceTest(AllocationBase):
    """C1: postLink/result_url загрузил платёж «new», параллельная сверка за это
    время отметила его оплаченным и разложила. Устаревшая копия не должна
    затереть статус/paid_at/amount_mismatch — иначе платёж «зависает» в new,
    сверка помечает его брошенным, а возврат банка игнорируется."""

    def stale_lookup(self, payment):
        """Подменяет поиск платежа по invoiceId: отдаёт копию, загруженную ДО оплаты."""
        stale = EpayPayment.objects.get(pk=payment.pk)
        real_filter = EpayPayment.objects.filter

        def fake_filter(*args, **kwargs):
            if kwargs.get('invoice_id') == payment.invoice_id and 'provider' in kwargs:
                found = mock.Mock()
                found.first.return_value = stale
                return found
            return real_filter(*args, **kwargs)
        return mock.patch.object(EpayPayment.objects, 'filter', side_effect=fake_filter)

    def pay_concurrently(self, payment):
        """«Другой поток»: сверка с банком отметила платёж оплаченным."""
        return services.mark_paid(EpayPayment.objects.get(pk=payment.pk), {'statusName': 'CHARGE'})

    def test_halyk_stale_postlink_keeps_paid_and_refund_stornos(self):
        payment = services.create_payment(self.receipt, self.user)
        lookup = self.stale_lookup(payment)
        self.pay_concurrently(payment)
        payload = {'invoiceId': payment.invoice_id, 'terminal': 'term-1', 'id': 'tx-9',
                   'cardMask': '440043...0128', 'reference': 'RRN1'}
        with lookup, mock.patch.object(services, '_post_form', return_value=TOKEN), \
                mock.patch.object(services, '_get_json',
                                  return_value=bank_status('CHARGE', payment.amount, payment.invoice_id)):
            services.handle_postlink(payload)

        payment.refresh_from_db()
        self.assertEqual(payment.status, EpayPayment.STATUS_PAID)
        self.assertIsNotNone(payment.paid_at)
        self.assertEqual(payment.reference, 'RRN1')
        self.assertEqual(self.card_rows().count(), 2)

        # Возврат банка теперь виден: оплаты позиций сторнируются
        self.halyk_sync(payment, 'REFUND')
        payment.refresh_from_db()
        self.assertEqual(payment.status, EpayPayment.STATUS_REFUNDED)
        self.assertEqual(ReceiptItemPayment.objects.filter(amount__lt=0).count(), 2)
        self.receipt.refresh_from_db()
        self.assertFalse(self.receipt.is_paid)

    def test_halyk_stale_postlink_keeps_amount_mismatch(self):
        first = services.create_payment(self.receipt, self.user)
        second = services.create_payment(self.receipt, self.user)
        services.mark_paid(first, {'statusName': 'CHARGE'})
        lookup = self.stale_lookup(second)
        self.assertTrue(self.pay_concurrently(second).amount_mismatch)
        with lookup, mock.patch.object(services, '_post_form', return_value=TOKEN), \
                mock.patch.object(services, '_get_json',
                                  return_value=bank_status('CHARGE', second.amount, second.invoice_id)):
            services.handle_postlink({'invoiceId': second.invoice_id, 'terminal': 'term-1'})
        second.refresh_from_db()
        self.assertEqual(second.status, EpayPayment.STATUS_PAID)
        self.assertTrue(second.amount_mismatch)

    def test_freedom_stale_result_keeps_paid(self):
        payment = services.create_payment(self.receipt, self.user, provider=FREEDOM)
        lookup = self.stale_lookup(payment)
        self.pay_concurrently(payment)
        params = {'pg_order_id': payment.invoice_id, 'pg_payment_id': '987654', 'pg_amount': '5000',
                  'pg_currency': 'KZT', 'pg_result': '1', 'pg_testing_mode': '1', 'pg_salt': 's1',
                  'pg_card_pan': '4111-11XX-XXXX-1111'}
        params['pg_sig'] = freedom.sign('result', params, SECRET)
        with lookup:
            status, _desc = freedom.handle_result(params, 'result')
        self.assertEqual(status, 'ok')
        payment.refresh_from_db()
        self.assertEqual(payment.status, EpayPayment.STATUS_PAID)
        self.assertIsNotNone(payment.paid_at)
        self.assertEqual(payment.card_mask, '4111-11XX-XXXX-1111')
        self.assertEqual(self.card_rows().count(), 2)

    def test_sync_pending_never_abandons_payment_with_allocation(self):
        """Старый «new» с раскладкой (статус затёрт) брошенным не помечается."""
        payment = services.mark_paid(services.create_payment(self.receipt, self.user),
                                     {'statusName': 'CHARGE'})
        EpayPayment.objects.filter(pk=payment.pk).update(
            status=EpayPayment.STATUS_NEW,
            created_at=timezone.now() - services.ABANDONED_AFTER - timedelta(minutes=5))
        with mock.patch.object(services, '_post_form', return_value=TOKEN), \
                mock.patch.object(services, '_get_json',
                                  return_value={'resultCode': '101', 'resultMessage': 'not found'}):
            services.sync_pending_payments()
        payment.refresh_from_db()
        self.assertNotEqual(payment.status, EpayPayment.STATUS_FAILED)
        self.assertEqual(payment.reason, '')

    def test_sync_pending_still_abandons_payment_without_allocation(self):
        payment = services.create_payment(self.receipt, self.user)
        EpayPayment.objects.filter(pk=payment.pk).update(
            created_at=timezone.now() - services.ABANDONED_AFTER - timedelta(minutes=5))
        with mock.patch.object(services, '_post_form', return_value=TOKEN), \
                mock.patch.object(services, '_get_json',
                                  return_value={'resultCode': '101', 'resultMessage': 'not found'}):
            counts = services.sync_pending_payments()
        payment.refresh_from_db()
        self.assertEqual(payment.status, EpayPayment.STATUS_FAILED)
        self.assertEqual(payment.reason, 'abandoned')
        self.assertEqual(counts['failed'], 1)

    # ── «Неудачный» из устаревшей копии не затирает оплату ──────────────────
    def assert_still_paid(self, payment):
        payment.refresh_from_db()
        self.assertEqual(payment.status, EpayPayment.STATUS_PAID)
        self.assertIsNotNone(payment.paid_at)
        self.assertEqual(self.card_rows().count(), 2)
        self.receipt.refresh_from_db()
        self.assertTrue(self.receipt.is_paid)

    def freedom_result(self, payment, lookup, **overrides):
        params = {'pg_order_id': payment.invoice_id, 'pg_payment_id': '987654', 'pg_amount': '5000',
                  'pg_currency': 'KZT', 'pg_result': '1', 'pg_testing_mode': '1', 'pg_salt': 's1'}
        params.update(overrides)
        params['pg_sig'] = freedom.sign('result', params, SECRET)
        with lookup:
            return freedom.handle_result(params, 'result')

    def test_halyk_stale_failed_sync_keeps_paid(self):
        payment = services.create_payment(self.receipt, self.user)
        stale = EpayPayment.objects.get(pk=payment.pk)
        self.pay_concurrently(payment)
        self.halyk_sync(stale, 'FAILED')
        self.assert_still_paid(payment)

    def test_freedom_stale_failed_sync_keeps_paid(self):
        payment = services.create_payment(self.receipt, self.user, provider=FREEDOM)
        stale = EpayPayment.objects.get(pk=payment.pk)
        self.pay_concurrently(payment)
        with mock.patch.object(freedom, '_http_post', return_value=paid_status(pg_payment_status='error')):
            services.sync_payment(stale)
        self.assert_still_paid(payment)

    def test_freedom_stale_result_failed_keeps_paid(self):
        payment = services.create_payment(self.receipt, self.user, provider=FREEDOM)
        lookup = self.stale_lookup(payment)
        self.pay_concurrently(payment)
        status, _desc = self.freedom_result(payment, lookup, pg_result='0')
        self.assertEqual(status, 'ok')
        self.assert_still_paid(payment)

    def test_freedom_stale_decline_keeps_paid_and_accepts(self):
        """Колбэк с неверной суммой на устаревшей копии: платёж уже «Оплачен» —
        не «Неудачный» и не отказ (иначе банк вернул бы оплаченные деньги)."""
        payment = services.create_payment(self.receipt, self.user, provider=FREEDOM)
        lookup = self.stale_lookup(payment)
        self.pay_concurrently(payment)
        status, _desc = self.freedom_result(payment, lookup, pg_amount='4000', pg_can_reject='1')
        self.assertEqual(status, 'ok')
        self.assert_still_paid(payment)

    def test_freedom_decline_still_rejects_new_payment(self):
        payment = services.create_payment(self.receipt, self.user, provider=FREEDOM)
        status, _desc = self.freedom_result(payment, self.stale_lookup(payment),
                                            pg_amount='4000', pg_can_reject='1')
        self.assertEqual(status, 'rejected')
        payment.refresh_from_db()
        self.assertEqual(payment.status, EpayPayment.STATUS_FAILED)
        self.assertEqual(payment.bank_status, 'rejected')

    def test_freedom_stale_revoked_on_paid_goes_to_refund_logic(self):
        """«Списано и возвращено» по устаревшей копии «new» (sync_pending_payments),
        а платёж уже «Оплачен» — это возврат оплаченного: сторно, не «Неудачный»."""
        payment = services.create_payment(self.receipt, self.user, provider=FREEDOM)
        stale = EpayPayment.objects.get(pk=payment.pk)
        self.pay_concurrently(payment)
        with mock.patch.object(freedom, '_http_post', return_value=paid_status(pg_refund_amount='-5000')):
            services.sync_payment(stale)
        payment.refresh_from_db()
        self.assertEqual(payment.status, EpayPayment.STATUS_REFUNDED)
        self.assertEqual(ReceiptItemPayment.objects.filter(amount__lt=0).count(), 2)

    def test_freedom_revoked_new_payment_still_failed(self):
        payment = services.create_payment(self.receipt, self.user, provider=FREEDOM)
        with mock.patch.object(freedom, '_http_post', return_value=paid_status(pg_refund_amount='-5000')):
            services.sync_payment(payment)
        payment.refresh_from_db()
        self.assertEqual(payment.status, EpayPayment.STATUS_FAILED)
        self.assertEqual(payment.bank_status, 'revoked')
        self.assertEqual(payment.reason, 'revoked')


class FreedomPartialRefundTest(AllocationBase):
    """Minor 2: частичный возврат Freedom Pay — не сторно всей раскладки, а
    расхождение + «Требует внимания»; полный возврат — как раньше."""

    def paid_freedom(self):
        payment = services.create_payment(self.receipt, self.user, provider=FREEDOM)
        payment.bank_transaction_id = '987654'
        payment.save(update_fields=['bank_transaction_id'])
        with mock.patch.object(freedom, '_http_post', return_value=paid_status()):
            return services.sync_payment(payment)

    def test_partial_refund_flags_without_storno(self):
        payment = self.paid_freedom()
        self.assertEqual(payment.status, EpayPayment.STATUS_PAID)
        with mock.patch.object(freedom, '_http_post', return_value=paid_status(pg_refund_amount='-2000')):
            services.sync_payment(payment)
            services.sync_payment(EpayPayment.objects.get(pk=payment.pk))  # повтор — без изменений

        payment.refresh_from_db()
        self.assertEqual(payment.status, EpayPayment.STATUS_PAID)
        self.assertTrue(payment.amount_mismatch)
        self.assertEqual(payment.bank_status, 'partial_refund')
        self.assertFalse(ReceiptItemPayment.objects.filter(amount__lt=0).exists())
        self.receipt.refresh_from_db()
        self.assertTrue(self.receipt.is_paid)
        self.assertTrue(self.receipt.needs_attention)
        self.assertEqual(self.receipt.attention_reason, 'Частичный возврат через банк — разобрать вручную')

    def test_full_refund_after_partial_stornos(self):
        payment = self.paid_freedom()
        with mock.patch.object(freedom, '_http_post', return_value=paid_status(pg_refund_amount='-2000')):
            services.sync_payment(payment)
        with mock.patch.object(freedom, '_http_post', return_value=paid_status(pg_refund_amount='-5000')):
            services.sync_payment(EpayPayment.objects.get(pk=payment.pk))
        payment.refresh_from_db()
        self.assertEqual(payment.status, EpayPayment.STATUS_REFUNDED)
        self.assertEqual(ReceiptItemPayment.objects.filter(amount__lt=0).count(), 2)
