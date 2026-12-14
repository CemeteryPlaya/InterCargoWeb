"""Тесты management-команды audit_receipt_amounts (исправление исторических сумм).

Запуск: python manage.py test myprofile.tests.test_audit_receipt_amounts --settings=cargo.settings_test
"""
import datetime
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from myprofile.models import Receipt, ReceiptItem, ReceiptItemPayment, TrackCode
from myprofile.receipt_money import amount_due, record_payment
from payments.models import EpayPayment

LEGACY = ReceiptItemPayment.METHOD_LEGACY
CARD = ReceiptItemPayment.METHOD_CARD
D = datetime.date(2026, 10, 6)


class Base(TestCase):
    def setUp(self):
        self.cli = User.objects.create_user(username='AUD0001')
        self._n = 0

    def receipt(self, *, total_price, total_weight, price_per_kg=0, created_at=D, **kw):
        return Receipt.objects.create(
            owner=self.cli, created_at=created_at, total_price=Decimal(total_price),
            total_weight=Decimal(total_weight), price_per_kg=Decimal(price_per_kg), **kw)

    def item(self, receipt, weight, price=0, rate=0, rate_override=None):
        self._n += 1
        track = TrackCode.objects.create(
            track_code=f'AUD{self._n:04d}', status='delivered', owner=self.cli,
            weight=Decimal(weight), delivered_date=D, rate_override=rate_override)
        return ReceiptItem.objects.create(
            receipt=receipt, track_code=track, weight=Decimal(weight),
            item_price=Decimal(price), item_rate=Decimal(rate))

    def mark_paid_legacy_way(self, receipt, paid_at):
        # Старые данные: is_paid выставлен напрямую, записей оплат нет.
        Receipt.objects.filter(pk=receipt.pk).update(is_paid=True, paid_at=paid_at)
        receipt.refresh_from_db()

    def epay(self, receipt, amount, allocation, **kw):
        self._n += 1
        return EpayPayment.objects.create(
            receipt=receipt, receipt_number=receipt.receipt_number if receipt else '',
            invoice_id=f'{900000 + self._n}', amount=Decimal(amount), terminal='t',
            secret_hash='x', status=kw.pop('status', EpayPayment.STATUS_PAID),
            allocation=allocation, **kw)

    def run_cmd(self, *args):
        out = StringIO()
        call_command('audit_receipt_amounts', *args, stdout=out, stderr=StringIO())
        return out.getvalue()

    def snapshot(self):
        return (
            sorted(Receipt.objects.values_list('id', 'total_price', 'total_weight', 'price_per_kg',
                                               'is_paid', 'paid_at')),
            sorted(ReceiptItem.objects.values_list('id', 'receipt_id', 'item_price', 'item_rate')),
            sorted(ReceiptItemPayment.objects.values_list('id', 'item_id', 'amount', 'method')),
        )

    def prices(self, receipt):
        return list(receipt.items.order_by('id').values_list('item_price', flat=True))


class ZeroPriceItemsTests(Base):
    """Раздел 1: позиции без цены (инвентаризация) получают тариф и цену."""

    def inventory_receipt(self, price_per_kg=0):
        r = self.receipt(total_price='5000', total_weight='2.500', price_per_kg=price_per_kg)
        self.item(r, '1.500')
        self.item(r, '1.000')
        return r

    def test_dry_run_changes_nothing(self):
        self.inventory_receipt()
        before = self.snapshot()
        out = self.run_cmd()
        self.assertEqual(self.snapshot(), before)
        self.assertIn('dry-run', out)

    def test_fix_restores_rate_from_total(self):
        r = self.inventory_receipt()
        self.run_cmd('--fix')
        r.refresh_from_db()
        self.assertEqual(self.prices(r), [Decimal('3000'), Decimal('2000')])
        self.assertEqual(set(r.items.values_list('item_rate', flat=True)), {Decimal('2000')})
        self.assertEqual(r.total_price, Decimal('5000'))

    def test_fix_uses_receipt_rate_and_keeps_total(self):
        r = self.receipt(total_price='4500', total_weight='2.500', price_per_kg='1800')
        self.item(r, '1.500')
        self.item(r, '1.000')
        self.run_cmd('--fix')
        r.refresh_from_db()
        self.assertEqual(set(r.items.values_list('item_rate', flat=True)), {Decimal('1800')})
        self.assertEqual(sum(self.prices(r)), Decimal('4500'))
        self.assertEqual(r.total_price, Decimal('4500'))

    def test_only_zero_items_get_the_remainder(self):
        r = self.receipt(total_price='5000', total_weight='2.500', price_per_kg='2000')
        priced = self.item(r, '1.500', price='3000', rate='2000')
        zero = self.item(r, '1.000')
        self.run_cmd('--fix')
        priced.refresh_from_db()
        zero.refresh_from_db()
        self.assertEqual(priced.item_price, Decimal('3000'))
        self.assertEqual(zero.item_price, Decimal('2000'))

    def test_rate_override_and_dibuyer_items_untouched(self):
        r = self.receipt(total_price='0', total_weight='1.000', price_per_kg='2000')
        free = self.item(r, '1.000', rate_override=Decimal('0'))
        partner = self.receipt(total_price='0', total_weight='1.000', price_per_kg='0',
                               source=Receipt.SOURCE_DIBUYER)
        p_item = self.item(partner, '1.000')
        self.run_cmd('--fix')
        free.refresh_from_db()
        p_item.refresh_from_db()
        self.assertEqual(free.item_price, Decimal('0'))
        self.assertEqual(p_item.item_price, Decimal('0'))

    def test_without_amount_or_rate_is_reported_for_manual_review(self):
        r = self.receipt(total_price='0', total_weight='1.000', price_per_kg='0')
        self.item(r, '1.000')
        out = self.run_cmd('--fix')
        self.assertEqual(self.prices(r), [Decimal('0')])
        self.assertIn(r.receipt_number, out)
        self.assertIn('вручную', out)

    def test_fix_on_finalized_receipt_works(self):
        r = self.inventory_receipt()
        Receipt.objects.filter(pk=r.pk).update(status='claimed', is_claimed=True)
        self.assertTrue(Receipt.objects.get(pk=r.pk).is_finalized)
        self.run_cmd('--fix')
        self.assertEqual(sum(self.prices(r)), Decimal('5000'))


class TotalMismatchTests(Base):
    """Раздел 2: total_price ≠ Σ item_price — вручную, кроме --set-total."""

    def ic_033355(self):
        # Позиции на 67 370 ₸, а сумма чека вручную исправлена в админке.
        r = self.receipt(total_price='58310', total_weight='35.000', price_per_kg='1924.86')
        self.item(r, '20.000', price='38497', rate='1924.86')
        self.item(r, '15.000', price='28873', rate='1924.86')
        return r

    def test_mismatch_is_reported_and_not_fixed_without_set_total(self):
        r = self.ic_033355()
        out = self.run_cmd('--fix')
        r.refresh_from_db()
        self.assertEqual(sum(self.prices(r)), Decimal('67370'))
        self.assertEqual(r.total_price, Decimal('58310'))
        self.assertIn(r.receipt_number, out)
        self.assertIn('вручную', out)

    def test_set_total_dry_run_prints_old_and_new_prices(self):
        r = self.ic_033355()
        before = self.snapshot()
        out = self.run_cmd('--set-total', f'{r.receipt_number}=58310')
        self.assertEqual(self.snapshot(), before)
        self.assertIn('38497', out)
        self.assertIn('33320', out)      # 58 310 × 20/35
        self.assertIn('24990', out)      # остаток

    def test_set_total_fix_distributes_by_weight(self):
        r = self.ic_033355()
        self.run_cmd('--fix', '--set-total', f'{r.receipt_number}=58310')
        r.refresh_from_db()
        self.assertEqual(self.prices(r), [Decimal('33320'), Decimal('24990')])
        self.assertEqual(r.total_price, Decimal('58310'))
        self.assertEqual(set(r.items.values_list('item_rate', flat=True)), {Decimal('1666.00')})

    def test_set_total_rejects_bad_format(self):
        with self.assertRaises(CommandError):
            self.run_cmd('--set-total', 'IC-000001')

    def test_set_total_unknown_receipt_is_reported(self):
        out = self.run_cmd('--fix', '--set-total', 'IC-999999=100')
        self.assertIn('IC-999999', out)

    def test_set_total_refuses_receipt_with_payments(self):
        r = self.ic_033355()
        record_payment([(r.items.first(), Decimal('1000'))], method=ReceiptItemPayment.METHOD_MANUAL)
        self.run_cmd('--fix', '--set-total', f'{r.receipt_number}=58310')
        self.assertEqual(sum(self.prices(r)), Decimal('67370'))

    def test_set_total_then_legacy_payment_matches_final_prices(self):
        r = self.ic_033355()
        paid_at = timezone.now() - datetime.timedelta(days=30)
        self.mark_paid_legacy_way(r, paid_at)
        self.run_cmd('--fix', '--set-total', f'{r.receipt_number}=58310')
        rows = ReceiptItemPayment.objects.filter(item__receipt=r, method=LEGACY)
        self.assertEqual(sum(rows.values_list('amount', flat=True)), Decimal('58310'))
        self.assertEqual(amount_due(r), Decimal('0'))


class LegacyPaidTests(Base):
    """Раздел 3: is_paid=True без записей оплат → legacy-оплаты на цену позиций."""

    def paid_receipt(self):
        r = self.receipt(total_price='5000', total_weight='2.500', price_per_kg='2000')
        self.item(r, '1.500', price='3000', rate='2000')
        self.item(r, '1.000', price='2000', rate='2000')
        self.paid_at = timezone.now() - datetime.timedelta(days=90)
        self.mark_paid_legacy_way(r, self.paid_at)
        return r

    def test_dry_run_creates_nothing(self):
        self.paid_receipt()
        out = self.run_cmd()
        self.assertFalse(ReceiptItemPayment.objects.exists())
        self.assertIn('dry-run', out)

    def test_fix_creates_legacy_rows_and_keeps_paid_at(self):
        r = self.paid_receipt()
        self.run_cmd('--fix')
        rows = ReceiptItemPayment.objects.filter(item__receipt=r).order_by('item_id')
        self.assertEqual([(p.amount, p.method, p.note) for p in rows],
                         [(Decimal('3000'), LEGACY, 'Миграция данных'),
                          (Decimal('2000'), LEGACY, 'Миграция данных')])
        r.refresh_from_db()
        self.assertTrue(r.is_paid)
        self.assertEqual(r.paid_at, self.paid_at)
        self.assertEqual(amount_due(r), Decimal('0'))

    def test_unpaid_dibuyer_and_zero_receipts_skipped(self):
        unpaid = self.receipt(total_price='2000', total_weight='1.000', price_per_kg='2000')
        self.item(unpaid, '1.000', price='2000', rate='2000')
        partner = self.receipt(total_price='0', total_weight='1.000', source=Receipt.SOURCE_DIBUYER)
        self.item(partner, '1.000')
        self.mark_paid_legacy_way(partner, timezone.now())
        free = self.receipt(total_price='0', total_weight='1.000', price_per_kg='2000')
        self.item(free, '1.000', rate_override=Decimal('0'))
        self.mark_paid_legacy_way(free, timezone.now())
        self.run_cmd('--fix')
        self.assertFalse(ReceiptItemPayment.objects.exists())

    def test_receipt_with_existing_rows_is_skipped(self):
        r = self.paid_receipt()
        first = r.items.order_by('id').first()
        ReceiptItemPayment.objects.create(item=first, amount=Decimal('3000'), method=CARD)
        self.run_cmd('--fix')
        self.assertEqual(ReceiptItemPayment.objects.count(), 1)

    def test_since_limits_receipts(self):
        old = self.paid_receipt()
        Receipt.objects.filter(pk=old.pk).update(created_at=datetime.date(2025, 1, 1))
        self.run_cmd('--fix', '--since', '2026-01-01')
        self.assertFalse(ReceiptItemPayment.objects.exists())
        self.run_cmd('--fix', '--since', '2024-12-31')
        self.assertTrue(ReceiptItemPayment.objects.exists())

    def test_error_in_one_receipt_does_not_stop_others(self):
        a = self.paid_receipt()
        b = self.paid_receipt()
        from myprofile.management.commands import audit_receipt_amounts as cmd
        real = cmd.record_payment
        calls = []

        def flaky(allocations, **kw):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError('сбой')
            return real(allocations, **kw)

        with mock.patch.object(cmd, 'record_payment', side_effect=flaky):
            out = self.run_cmd('--fix')
        self.assertIn('сбой', out)
        covered = [r for r in (a, b) if ReceiptItemPayment.objects.filter(item__receipt=r).exists()]
        self.assertEqual(len(covered), 1)


class UnsettledPaidReceiptTests(Base):
    """Fix round 1: оплаченный чек с несходящейся суммой не получает legacy-оплат."""

    def ic_033355_paid(self):
        r = self.receipt(total_price='58310', total_weight='35.000', price_per_kg='1924.86')
        self.item(r, '20.000', price='38497', rate='1924.86')
        self.item(r, '15.000', price='28873', rate='1924.86')
        self.mark_paid_legacy_way(r, timezone.now() - datetime.timedelta(days=30))
        return r

    def test_paid_mismatch_without_set_total_writes_nothing_and_is_reported(self):
        r = self.ic_033355_paid()
        dry = self.run_cmd()
        out = self.run_cmd('--fix')
        self.assertFalse(ReceiptItemPayment.objects.exists())
        for text in (dry, out):
            self.assertIn(f'--set-total {r.receipt_number}=СУММА', text)
            self.assertIn('решить до выката', text)
        r.refresh_from_db()
        self.assertTrue(r.is_paid)

    def test_set_total_on_later_run_picks_receipt_up(self):
        r = self.ic_033355_paid()
        self.run_cmd('--fix')
        self.assertFalse(ReceiptItemPayment.objects.exists())
        self.run_cmd('--fix', '--set-total', f'{r.receipt_number}=58310')
        rows = ReceiptItemPayment.objects.filter(item__receipt=r, method=LEGACY)
        self.assertEqual(sum(rows.values_list('amount', flat=True)), Decimal('58310'))

    def test_paid_with_unresolved_zero_item_writes_nothing(self):
        # Раздел 1 не может восстановить цену: сумма чека уже покрыта другой позицией.
        r = self.receipt(total_price='2000', total_weight='2.000', price_per_kg='0')
        self.item(r, '1.000', price='2000', rate='2000')
        self.item(r, '1.000')
        self.mark_paid_legacy_way(r, timezone.now())
        dry = self.run_cmd()
        out = self.run_cmd('--fix')
        self.assertFalse(ReceiptItemPayment.objects.exists())
        self.assertIn('без цены не восстановлены', dry)
        self.assertIn('без цены не восстановлены', out)

    def test_failed_set_total_apply_blocks_legacy_rows(self):
        r = self.ic_033355_paid()
        from myprofile.management.commands import audit_receipt_amounts as cmd
        with mock.patch.object(cmd.Command, '_apply_prices', side_effect=RuntimeError('сбой записи')):
            out = self.run_cmd('--fix', '--set-total', f'{r.receipt_number}=58310')
        self.assertIn('сбой записи', out)
        self.assertFalse(ReceiptItemPayment.objects.exists())
        self.assertEqual(sum(self.prices(r)), Decimal('67370'))


class PlanningErrorTests(Base):
    """Fix round 1: исключение при планировании одного чека не прерывает прогон."""

    def test_planning_exception_is_reported_and_run_continues(self):
        from myprofile.management.commands import audit_receipt_amounts as cmd
        first = self.receipt(total_price='2000', total_weight='1.000')
        self.item(first, '1.000')
        second = self.receipt(total_price='3000', total_weight='1.000')
        self.item(second, '1.000')
        real = cmd.Command._plan_zero_prices

        def flaky(self_cmd, receipt):
            if receipt.pk == first.pk:
                raise RuntimeError('битые данные')
            return real(self_cmd, receipt)

        with mock.patch.object(cmd.Command, '_plan_zero_prices', autospec=True, side_effect=flaky):
            dry = self.run_cmd()
            out = self.run_cmd('--fix')
        for text in (dry, out):
            self.assertIn(f'[ошибка] чек {first.receipt_number}: битые данные', text)
            self.assertIn('Итог', text)
        self.assertEqual(self.prices(first), [Decimal('0')])
        self.assertEqual(self.prices(second), [Decimal('3000')])


class EpayAllocationTests(Base):
    """Раздел 4: оплаченные EpayPayment без раскладки."""

    def receipt_with_items(self):
        r = self.receipt(total_price='5000', total_weight='2.500', price_per_kg='2000')
        a = self.item(r, '1.500', price='3000', rate='2000')
        b = self.item(r, '1.000', price='2000', rate='2000')
        return r, a, b

    def test_fix_allocates_by_snapshot(self):
        r, a, b = self.receipt_with_items()
        p = self.epay(r, '5000', [{'item_id': a.id, 'amount': '3000'}, {'item_id': b.id, 'amount': '2000'}])
        before = self.snapshot()
        self.run_cmd()
        self.assertEqual(self.snapshot(), before)
        self.run_cmd('--fix')
        rows = ReceiptItemPayment.objects.filter(epay_payment=p, method=CARD)
        self.assertEqual(sorted(rows.values_list('item_id', 'amount')),
                         sorted([(a.id, Decimal('3000')), (b.id, Decimal('2000'))]))
        r.refresh_from_db()
        self.assertTrue(r.is_paid)

    def test_fix_allocates_by_receipt_without_snapshot(self):
        r, a, b = self.receipt_with_items()
        p = self.epay(r, '5000', [])
        self.run_cmd('--fix')
        self.assertEqual(ReceiptItemPayment.objects.filter(epay_payment=p).count(), 2)

    def test_missing_item_is_reported(self):
        r, a, b = self.receipt_with_items()
        p = self.epay(r, '5000', [{'item_id': a.id, 'amount': '3000'}, {'item_id': 999999, 'amount': '2000'}])
        out = self.run_cmd('--fix')
        self.assertFalse(ReceiptItemPayment.objects.exists())
        self.assertIn(p.invoice_id, out)

    def test_receipt_already_covered_by_legacy_is_reported_not_double_paid(self):
        # Старый mark_paid ставил is_paid=True → раздел 3 пишет legacy, раздел 4 не дублирует.
        r, a, b = self.receipt_with_items()
        self.mark_paid_legacy_way(r, timezone.now() - datetime.timedelta(days=5))
        p = self.epay(r, '5000', [{'item_id': a.id, 'amount': '3000'}, {'item_id': b.id, 'amount': '2000'}])
        out = self.run_cmd('--fix')
        self.assertFalse(ReceiptItemPayment.objects.filter(epay_payment=p).exists())
        self.assertEqual(ReceiptItemPayment.objects.filter(method=LEGACY).count(), 2)
        self.assertIn(p.invoice_id, out)

    def test_dry_run_reports_legacy_covered_epay_too(self):
        r, a, b = self.receipt_with_items()
        self.mark_paid_legacy_way(r, timezone.now())
        p = self.epay(r, '5000', [{'item_id': a.id, 'amount': '3000'}, {'item_id': b.id, 'amount': '2000'}])
        out = self.run_cmd()
        self.assertIn(p.invoice_id, out)

    def test_unpaid_and_mismatch_payments_ignored_or_reported(self):
        r, a, b = self.receipt_with_items()
        alloc = [{'item_id': a.id, 'amount': '3000'}, {'item_id': b.id, 'amount': '2000'}]
        self.epay(r, '5000', alloc, status=EpayPayment.STATUS_NEW)
        bad = self.epay(r, '5000', alloc, amount_mismatch=True)
        out = self.run_cmd('--fix')
        self.assertFalse(ReceiptItemPayment.objects.exists())
        self.assertIn(bad.invoice_id, out)


class IdempotencyTests(Base):
    def test_second_fix_changes_nothing(self):
        inv = self.receipt(total_price='5000', total_weight='2.500')
        self.item(inv, '1.500')
        self.item(inv, '1.000')
        self.mark_paid_legacy_way(inv, timezone.now() - datetime.timedelta(days=3))
        manual = self.receipt(total_price='58310', total_weight='35.000', price_per_kg='1924.86')
        self.item(manual, '20.000', price='38497', rate='1924.86')
        self.item(manual, '15.000', price='28873', rate='1924.86')
        self.mark_paid_legacy_way(manual, timezone.now() - datetime.timedelta(days=3))
        epay_r = self.receipt(total_price='2000', total_weight='1.000', price_per_kg='2000')
        e_item = self.item(epay_r, '1.000', price='2000', rate='2000')
        self.epay(epay_r, '2000', [{'item_id': e_item.id, 'amount': '2000'}])
        args = ('--fix', '--set-total', f'{manual.receipt_number}=58310')

        self.run_cmd(*args)
        after_first = self.snapshot()
        self.assertEqual(sum(self.prices(inv)), Decimal('5000'))
        self.assertEqual(sum(self.prices(manual)), Decimal('58310'))
        self.assertEqual(ReceiptItemPayment.objects.count(), 5)

        out = self.run_cmd(*args)
        self.assertEqual(self.snapshot(), after_first)
        self.assertIn('Изменено записей: 0', out)
