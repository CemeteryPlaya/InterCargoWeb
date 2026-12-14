"""Тесты выдачи посылок по штрихкоду пакета (extraditions).

NB: warehouse_quick_issue_receipt не тестируется на sqlite — использует
pg_advisory_xact_lock (Postgres-only).
"""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from myprofile.models import (
    Extradition, ExtraditionPackage, ExtraditionSession, Receipt, ReceiptItem,
    StorageCell, TrackCode,
)
from register.models import PickupPoint, UserProfile

User = get_user_model()


class ExtraditionBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.pp = PickupPoint.objects.create(address='A', premise_name='PP')
        cls.staff = User.objects.create_user(username='issuer', password='p')
        UserProfile.objects.create(user=cls.staff, phone='1', pickup=cls.pp, is_staff=True)
        cls.cli = User.objects.create_user(username='RCV', password='p', first_name='Иван')
        UserProfile.objects.create(user=cls.cli, phone='2', pickup=cls.pp, language='ru')

    def _package_with_track(self, status='accepted_pvz', barcode=None):
        pkg = ExtraditionPackage.objects.create(user=self.cli, barcode=barcode or '')
        receipt = Receipt.objects.create(
            owner=self.cli, status=status, price_per_kg=Decimal('1000'),
            total_weight=Decimal('2.000'), total_price=Decimal('2000'),
        )
        track = TrackCode.objects.create(
            track_code=f'EX{pkg.id}', status='ready', owner=self.cli, weight=Decimal('2.000'),
        )
        ReceiptItem.objects.create(receipt=receipt, track_code=track, weight=Decimal('2.000'),
                                   item_rate=Decimal('1000'))
        pkg.receipts.add(receipt)
        return pkg, receipt, track


class ExtraditionAccessTests(ExtraditionBase):
    def test_client_forbidden(self):
        c = Client()
        c.login(username='RCV', password='p')
        resp = c.get(reverse('extradition'))
        self.assertEqual(resp.status_code, 403)

    def test_staff_ok(self):
        c = Client()
        c.login(username='issuer', password='p')
        resp = c.get(reverse('extradition'))
        self.assertEqual(resp.status_code, 200)

    def test_page_without_ab_noise(self):
        """A/B: без «Оператор:», без «(обязательно)», «Очистить» скрыта до поиска."""
        import re
        c = Client()
        c.login(username='issuer', password='p')
        html = c.get(reverse('extradition')).content.decode()
        self.assertNotIn('Оператор:', html)
        self.assertNotIn('(обязательно)', html)
        self.assertIn('Например, PKG-…', html)
        self.assertRegex(html, re.compile(r'id="clearBtn"\s+class="hidden '))
        # ПВЗ оператора по-прежнему показан
        self.assertIn('ПВЗ:', html)


class ExtraditionIssueTests(ExtraditionBase):
    def setUp(self):
        self.client = Client()
        self.client.login(username='issuer', password='p')

    def test_no_barcode(self):
        resp = self.client.post(reverse('extradition'), {'barcode': ''})
        self.assertRedirects(resp, reverse('extradition'))

    def test_unknown_barcode(self):
        resp = self.client.post(reverse('extradition'), {'barcode': 'NOPE'})
        self.assertRedirects(resp, reverse('extradition'))

    def test_empty_package(self):
        pkg = ExtraditionPackage.objects.create(user=self.cli)
        resp = self.client.post(reverse('extradition'), {'barcode': pkg.barcode})
        self.assertRedirects(resp, reverse('extradition'))

    def test_already_issued(self):
        pkg, _, _ = self._package_with_track()
        pkg.is_issued = True
        pkg.save()
        resp = self.client.post(reverse('extradition'), {'barcode': pkg.barcode})
        self.assertRedirects(resp, reverse('extradition'))

    def test_successful_issue(self):
        StorageCell.objects.create(pickup_point=self.pp, cell_number='1', user=self.cli)
        pkg, receipt, track = self._package_with_track()

        resp = self.client.post(reverse('extradition'),
                                {'barcode': pkg.barcode, 'comment': 'выдал'})
        self.assertRedirects(resp, reverse('extradition'))

        pkg.refresh_from_db()
        track.refresh_from_db()
        self.assertTrue(pkg.is_issued)
        self.assertEqual(track.status, 'claimed')
        self.assertTrue(Extradition.objects.filter(package=pkg).exists())
        # Ячейка хранения удалена после выдачи
        self.assertFalse(StorageCell.objects.filter(user=self.cli, pickup_point=self.pp).exists())


class SearchPackageTests(ExtraditionBase):
    def setUp(self):
        self.client = Client()
        self.client.login(username='issuer', password='p')

    def test_no_access_for_client(self):
        c = Client()
        c.login(username='RCV', password='p')
        resp = c.get(reverse('extradition_search'), {'barcode': 'X'})
        self.assertEqual(resp.status_code, 403)

    def test_no_barcode(self):
        resp = self.client.get(reverse('extradition_search'), {'barcode': ''})
        self.assertEqual(resp.status_code, 400)

    def test_unknown_barcode(self):
        resp = self.client.get(reverse('extradition_search'), {'barcode': 'GHOST'})
        self.assertEqual(resp.status_code, 404)
        self.assertFalse(resp.json()['found'])

    def test_found_returns_data_and_opens_session(self):
        pkg, receipt, track = self._package_with_track()
        resp = self.client.get(reverse('extradition_search'), {'barcode': pkg.barcode})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data['found'])
        self.assertEqual(data['owner'], 'RCV')
        self.assertEqual(len(data['receipts']), 1)
        self.assertEqual(data['receipts'][0]['tracks'][0]['track_code'], track.track_code)
        # сессия выдачи создана
        self.assertTrue(ExtraditionSession.objects.filter(package=pkg).exists())


class IssueScreenMoneyTests(ExtraditionBase):
    """Экран выдачи: «К оплате» / «Вернуть клиенту», выдача пишет оплату on_issue."""

    def setUp(self):
        self.client = Client()
        self.client.login(username='issuer', password='p')

    def _priced_package(self):
        from myprofile.models import ReceiptItemPayment
        from myprofile.receipt_money import record_payment
        pkg = ExtraditionPackage.objects.create(user=self.cli)
        receipt = Receipt.objects.create(owner=self.cli, status='accepted_pvz',
                                         price_per_kg=Decimal('1000'))
        items = []
        for code, price in (('MP1', '2000'), ('MP2', '2000'), ('MP3', '1000')):
            track = TrackCode.objects.create(track_code=code, status='ready', owner=self.cli,
                                             weight=Decimal('2.000'))
            items.append(ReceiptItem.objects.create(
                receipt=receipt, track_code=track, weight=Decimal('2.000'),
                item_rate=Decimal('1000'), item_price=Decimal(price)))
        a, b, c = items
        card = ReceiptItemPayment.METHOD_CARD
        record_payment([(a, Decimal('2000')), (b, Decimal('2000'))], method=card)
        # Цену оплаченной позиции снизили через админку → переплата 500
        ReceiptItem.objects.filter(pk=b.pk).update(item_price=Decimal('1500'))
        pkg.receipts.add(receipt)
        return pkg, receipt, items

    def test_extradition_screen_shows_due_and_refund(self):
        pkg, receipt, _items = self._priced_package()

        data = self.client.get(reverse('extradition_search'), {'barcode': pkg.barcode}).json()

        r = data['receipts'][0]
        self.assertEqual(r['total_price'], 4500)
        self.assertEqual(r['paid_card'], 4000)
        self.assertEqual(r['due'], 1000)
        self.assertEqual(r['refund'], 500)
        self.assertEqual(data['package_due'], 1000)
        self.assertEqual(data['package_refund'], 500)

        html = self.client.get(reverse('extradition')).content.decode()
        self.assertIn('К оплате', html)
        self.assertIn('Вернуть клиенту', html)
        self.assertIn('id="packageDue"', html)
        self.assertIn('id="packageRefund"', html)

    def test_issue_records_on_issue_payments(self):
        from myprofile.models import ReceiptItemPayment
        from myprofile.receipt_money import amount_due, overpaid
        pkg, receipt, (a, b, c) = self._priced_package()

        self.client.post(reverse('extradition'), {'barcode': pkg.barcode})

        on_issue = ReceiptItemPayment.objects.filter(method=ReceiptItemPayment.METHOD_ON_ISSUE)
        self.assertEqual(sorted((p.item_id, p.amount) for p in on_issue),
                         sorted([(b.id, Decimal('-500')), (c.id, Decimal('1000'))]))
        receipt.refresh_from_db()
        self.assertTrue(receipt.is_paid)
        self.assertEqual(receipt.status, 'claimed')
        self.assertEqual(amount_due(receipt), Decimal('0'))
        self.assertEqual(overpaid(receipt), Decimal('0'))

    def test_issue_fallback_branch_records_on_issue_payment(self):
        """Чек в неожиданном статусе (pending) — запасная ветка тоже пишет оплату."""
        from myprofile.models import ReceiptItemPayment
        pkg, receipt, track = self._package_with_track(status='pending')
        item = receipt.items.get()
        ReceiptItem.objects.filter(pk=item.pk).update(item_price=Decimal('2000'))

        self.client.post(reverse('extradition'), {'barcode': pkg.barcode})

        receipt.refresh_from_db()
        self.assertEqual(receipt.status, 'claimed')
        self.assertTrue(receipt.is_paid)
        p = ReceiptItemPayment.objects.get()
        self.assertEqual((p.item_id, p.amount, p.method),
                         (item.id, Decimal('2000'), ReceiptItemPayment.METHOD_ON_ISSUE))


class IssueScreenBankRefundTests(ExtraditionBase):
    """Переплата картой из платежа с расхождением (двойное списание): экран
    выдачи пакета показывает «вернуть через банк», а не сумму наличными, и
    выдача не пишет возврат наличными (иначе клиенту вернут дважды)."""

    def setUp(self):
        self.client = Client()
        self.client.login(username='issuer', password='p')

    def _double_charged_package(self):
        from myprofile.models import ReceiptItemPayment
        from myprofile.receipt_money import record_payment
        from payments.models import EpayPayment
        pkg = ExtraditionPackage.objects.create(user=self.cli)
        receipt = Receipt.objects.create(owner=self.cli, status='accepted_pvz',
                                         price_per_kg=Decimal('1000'))
        track = TrackCode.objects.create(track_code='BR1', status='ready', owner=self.cli,
                                         weight=Decimal('2.000'))
        item = ReceiptItem.objects.create(receipt=receipt, track_code=track, weight=Decimal('2.000'),
                                          item_rate=Decimal('1000'), item_price=Decimal('2000'))
        card = ReceiptItemPayment.METHOD_CARD
        for n, mismatch in ((1, False), (2, True)):
            epay = EpayPayment.objects.create(
                receipt=receipt, invoice_id=f'20000000000{n}', amount=Decimal('2000'), terminal='t',
                secret_hash='s', status=EpayPayment.STATUS_PAID, amount_mismatch=mismatch)
            record_payment([(item, Decimal('2000'))], method=card, epay_payment=epay)
        pkg.receipts.add(receipt)
        return pkg, receipt, item

    def test_search_shows_bank_refund_not_cash(self):
        pkg, receipt, item = self._double_charged_package()

        data = self.client.get(reverse('extradition_search'), {'barcode': pkg.barcode}).json()

        r = data['receipts'][0]
        self.assertEqual(r['due'], 0)
        self.assertEqual(r['refund'], 0)
        self.assertEqual(r['bank_refund'], 2000)
        self.assertEqual(data['package_refund'], 0)
        html = self.client.get(reverse('extradition')).content.decode()
        self.assertIn('data-bank-refund="Переплата картой — вернуть через банк"', html)

    def test_issue_does_not_cash_refund_and_flags_attention(self):
        from myprofile.models import ReceiptItemPayment
        pkg, receipt, item = self._double_charged_package()

        self.client.post(reverse('extradition'), {'barcode': pkg.barcode})

        self.assertFalse(ReceiptItemPayment.objects.filter(amount__lt=0).exists())
        receipt.refresh_from_db()
        self.assertEqual(receipt.status, 'claimed')
        self.assertTrue(receipt.needs_attention)
        self.assertEqual(receipt.attention_reason, 'Переплата картой — вернуть через банк')


class IssueScreenPaidEarlierTests(ExtraditionBase):
    """spec §5.5: у позиции с оплатой — «Оплачено ранее X» / «Оплачено»."""

    def setUp(self):
        self.client = Client()
        self.client.login(username='issuer', password='p')

    def test_search_returns_item_paid_and_page_has_label(self):
        from myprofile.models import ReceiptItemPayment
        from myprofile.receipt_money import record_payment
        pkg, receipt, track = self._package_with_track()
        item = receipt.items.get()
        ReceiptItem.objects.filter(pk=item.pk).update(item_price=Decimal('2000'))
        record_payment([(item, Decimal('1500'))], method=ReceiptItemPayment.METHOD_CARD)

        data = self.client.get(reverse('extradition_search'), {'barcode': pkg.barcode}).json()

        t = data['receipts'][0]['tracks'][0]
        self.assertEqual((t['price'], t['paid'], t['due']), (2000, 1500, 500))
        html = self.client.get(reverse('extradition')).content.decode()
        self.assertIn('data-paid-earlier="Оплачено ранее"', html)


class WarehouseReceiptsMoneyTests(ExtraditionBase):
    """Быстрая выдача со склада: JSON чеков клиента несёт «к оплате» и «картой»."""

    def test_warehouse_receipts_expose_due_and_paid_card(self):
        from myprofile.models import ReceiptItemPayment
        from myprofile.receipt_money import record_payment
        c = Client()
        c.login(username='issuer', password='p')
        pkg, receipt, track = self._package_with_track()
        item = receipt.items.get()
        ReceiptItem.objects.filter(pk=item.pk).update(item_price=Decimal('2000'))
        record_payment([(item, Decimal('1200'))], method=ReceiptItemPayment.METHOD_CARD)

        data = c.get(reverse('warehouse_get_receipts'), {'user_id': self.cli.id}).json()

        r = data['receipts'][0]
        self.assertEqual((r['total_price'], r['paid_card'], r['due']), (2000, 1200, 800))
