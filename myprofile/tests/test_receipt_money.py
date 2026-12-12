"""Единая сумма чека (receipt_money).

Запуск: python manage.py test myprofile.tests.test_receipt_money --settings=cargo.settings_test
"""
import datetime
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase

from myprofile.models import CustomerDiscount, GlobalSettings, Receipt, ReceiptItem, TrackCode
from myprofile.receipt_money import receipt_total, round_tenge, split_amount_by_weight, track_prices

D = datetime.date(2026, 10, 6)


class Base(TestCase):
    def setUp(self):
        GlobalSettings.objects.create(price_per_kg=Decimal('2000'))
        self.cli = User.objects.create_user(username='MON1001')

    def track(self, code, weight='2.000', **kw):
        return TrackCode.objects.create(track_code=code, status='delivered', owner=self.cli,
                                        weight=Decimal(weight), delivered_date=D, **kw)

    def receipt(self, **kw):
        return Receipt.objects.create(owner=self.cli, total_weight=0, total_price=0,
                                      price_per_kg=kw.pop('price_per_kg', 2000), created_at=D, **kw)


class ReceiptTotalTests(Base):
    def test_round_tenge_half_up(self):
        self.assertEqual(round_tenge(Decimal('2.5')), Decimal('3'))

    def test_receipt_total_is_sum_of_item_prices(self):
        r = self.receipt(price_per_kg=999)
        ReceiptItem.objects.create(receipt=r, track_code=self.track('A1'),
                                   item_rate=2000, item_price=4000)
        ReceiptItem.objects.create(receipt=r, track_code=self.track('A2'),
                                   item_rate=1859, item_price=1859)
        self.assertEqual(receipt_total(r), Decimal('5859'))

    def test_receipt_total_zero_for_dibuyer_receipt(self):
        r = self.receipt(source=Receipt.SOURCE_DIBUYER)
        ReceiptItem.objects.create(receipt=r, track_code=self.track('A3'),
                                   item_rate=2000, item_price=4000)
        self.assertEqual(receipt_total(r), Decimal('0'))


class TrackPricesTests(Base):
    def test_track_prices_uses_item_price_when_in_receipt(self):
        t = self.track('B1')
        r = self.receipt()
        ReceiptItem.objects.create(receipt=r, track_code=t, item_rate=1859, item_price=3718)
        CustomerDiscount.objects.create(user=self.cli, amount_per_kg=500, active=True)
        self.assertEqual(track_prices([t], partner_ids=set())[t.id], (Decimal('3718'), False))

    def test_track_prices_estimates_without_receipt(self):
        t = self.track('B2')
        CustomerDiscount.objects.create(user=self.cli, amount_per_kg=500, active=True)
        self.assertEqual(track_prices([t], partner_ids=set())[t.id], (Decimal('3000'), True))

    def test_track_prices_partner_and_override(self):
        p = self.track('B3')
        o = self.track('B4', rate_override=Decimal('0'))
        h = self.track('B5', historical_price_per_kg=Decimal('1500'))
        res = track_prices([p, o, h], partner_ids={p.id})
        self.assertEqual(res[p.id][0], Decimal('0'))
        self.assertEqual(res[o.id][0], Decimal('0'))
        self.assertEqual(res[h.id], (round_tenge(Decimal('2') * 1500), True))


class CrossScreenConsistencyTests(TestCase):
    """Одна сумма чека на всех экранах и в документах (Σ item_price).

    Сегодня скидки нет (вчерашняя разовая истекла), чек считан по двум тарифам:
    старые фолбэки (вес × price_per_kg чека / сегодняшний тариф) дали бы другую сумму.
    """
    S = Decimal('5470')   # 1.235 × 2000 = 2470  +  2.000 × 1500 = 3000

    @classmethod
    def setUpTestData(cls):
        from django.utils import timezone
        from register.models import PickupPoint, UserProfile
        cls.today = timezone.localdate()
        cls.pp = PickupPoint.objects.create(address='A', premise_name='PP')
        GlobalSettings.objects.create(price_per_kg=Decimal('2000'))
        cls.staff = User.objects.create_user(username='xstaff', password='p')
        UserProfile.objects.create(user=cls.staff, phone='1', pickup=cls.pp, is_staff=True)
        cls.cli = User.objects.create_user(username='XCLI', password='p')
        UserProfile.objects.create(user=cls.cli, phone='2', pickup=cls.pp, language='ru')
        CustomerDiscount.objects.create(user=cls.cli, amount_per_kg=500, active=False)

        cls.t1 = TrackCode.objects.create(track_code='X1', status='delivered', owner=cls.cli,
                                          weight=Decimal('1.235'), delivered_date=cls.today)
        cls.t2 = TrackCode.objects.create(track_code='X2', status='delivered', owner=cls.cli,
                                          weight=Decimal('2.000'), delivered_date=cls.today)
        cls.receipt = Receipt.objects.create(
            owner=cls.cli, status='accepted_pvz', total_weight=Decimal('3.235'),
            total_price=cls.S, price_per_kg=Decimal('2000'), created_at=cls.today,
            pickup=cls.pp, pickup_point=str(cls.pp))
        ReceiptItem.objects.create(receipt=cls.receipt, track_code=cls.t1, weight=Decimal('1.235'),
                                   item_rate=Decimal('2000'), item_price=Decimal('2470'))
        ReceiptItem.objects.create(receipt=cls.receipt, track_code=cls.t2, weight=Decimal('2.000'),
                                   item_rate=Decimal('1500'), item_price=Decimal('3000'))

    def _staff(self):
        self.client.login(username='xstaff', password='p')

    def test_same_amount_everywhere(self):
        from django.urls import reverse
        from myprofile.models import ClientRegistry, ExtraditionPackage
        from payments.services import receipt_amount
        S = self.S

        # сводка прихода
        self._staff()
        resp = self.client.get(reverse('arrival_summary'), {'date': self.today.isoformat()})
        client = resp.context['pickups'][self.pp.id]['clients'][self.cli.id]
        self.assertEqual(Decimal(client['total_price']), S)
        self.assertFalse(client['is_estimate'])

        # печатные чеки
        resp = self.client.post(reverse('print_documents'), {
            'action': 'print_checks', 'check_date': self.today.isoformat(),
            'pickup_points': [str(self.pp.id)]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([c['total_sum'] for c in resp.context['checks']], [int(S)])

        # реестр клиентов
        registry = ClientRegistry.objects.create(
            registry_date=self.today, pickup_points=[str(self.pp.id)])
        registry.track_codes.set([self.t1, self.t2])
        resp = self.client.get(reverse('client_registry_pdf', args=[registry.id]))
        self.assertEqual(Decimal(resp.context['all_sum_total']), S)

        # выдача по штрихкоду пакета
        pkg = ExtraditionPackage.objects.create(user=self.cli, barcode='FST-PKG-X')
        pkg.receipts.add(self.receipt)
        resp = self.client.get(reverse('extradition_search'), {'barcode': pkg.barcode})
        rd = resp.json()['receipts'][0]
        self.assertEqual(Decimal(rd['total_price']), S)
        self.assertEqual(sorted(t['price'] for t in rd['tracks']), [2470, 3000])

        # экран клиента «Чеки»
        self.client.logout()
        self.client.login(username='XCLI', password='p')
        resp = self.client.get(reverse('delivered_posts'))
        self.assertEqual(resp.context['receipts'][0].computed_price, S)

        # оплата и бот
        self.assertEqual(receipt_amount(self.receipt), S)
        from tgbot.bot.workers.notifications import _format_delivery_notification
        text, _kb = _format_delivery_notification.func(
            self.cli.id, [{'track_code': 'X1', 'weight': 1.235}, {'track_code': 'X2', 'weight': 2.0}])
        self.assertIn('5470', text)
        self.assertIn('2470', text)

    def test_summary_marks_estimate_for_tracks_without_receipt(self):
        from django.urls import reverse
        TrackCode.objects.create(track_code='X3', status='delivered', owner=self.cli,
                                 weight=Decimal('1.000'), delivered_date=self.today)
        self._staff()
        resp = self.client.get(reverse('arrival_summary'), {'date': self.today.isoformat()})
        client = resp.context['pickups'][self.pp.id]['clients'][self.cli.id]
        self.assertTrue(client['is_estimate'])
        self.assertEqual(Decimal(client['total_price']), self.S + Decimal('2000'))
        self.assertContains(resp, 'предварительно')


class SplitAmountByWeightTests(TestCase):
    def test_sum_equals_total(self):
        parts = split_amount_by_weight(Decimal('10000'), [Decimal('1')] * 3)
        self.assertEqual(parts, [Decimal('3333'), Decimal('3333'), Decimal('3334')])
        self.assertEqual(sum(parts), Decimal('10000'))

    def test_proportional(self):
        parts = split_amount_by_weight(Decimal('1000'), [Decimal('1'), Decimal('3')])
        self.assertEqual(parts, [Decimal('250'), Decimal('750')])

    def test_zero_total_and_zero_weights(self):
        self.assertEqual(split_amount_by_weight(Decimal('0'), [Decimal('1')] * 2),
                         [Decimal('0'), Decimal('0')])
        parts = split_amount_by_weight(Decimal('100'), [Decimal('0')] * 3)
        self.assertEqual(sum(parts), Decimal('100'))

    def test_empty(self):
        self.assertEqual(split_amount_by_weight(Decimal('5'), []), [])
