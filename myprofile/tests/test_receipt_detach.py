"""Вынос недовезённых позиций (detach_items) и взятие в доставку (spec §5.5).

Посылка не поехала со своим чеком (водитель не взял, на ПВЗ её нет) — позиция
уходит в pending-чек своего ключа (новый номер и QR при отсутствии) и уносит с
собой оплаты: клиент не платит дважды. Цена позиции при выносе не меняется.

Запуск: python manage.py test myprofile.tests.test_receipt_detach --settings=cargo.settings_test
"""
import datetime
import json
from decimal import Decimal

from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from myprofile.models import (
    ExtraditionPackage, Receipt, ReceiptItem, ReceiptItemPayment, ReceiptQrCode, TrackCode,
)
from myprofile.receipt_lifecycle import detach_items, issue_to_client
from myprofile.receipt_money import amount_due, record_payment
from myprofile.receipt_pickup import sync_pending_receipts_safely
from register.models import PickupPoint, UserProfile

D = datetime.date(2026, 12, 1)
RATE = Decimal('2000')
CARD = ReceiptItemPayment.METHOD_CARD
ON_ISSUE = ReceiptItemPayment.METHOD_ON_ISSUE


class Base(TestCase):
    def setUp(self):
        self.pp = PickupPoint.objects.create(address='Пушкина 8', premise_name='PP')
        self.driver = User.objects.create_user(username='drv', password='p')
        UserProfile.objects.create(user=self.driver, phone='1', pickup=self.pp, is_driver=True)
        self.cli = User.objects.create_user(username='DET1001', password='p')
        UserProfile.objects.create(user=self.cli, phone='2', pickup=self.pp, language='ru')

    def _track(self, code, weight='1.000', **kw):
        return TrackCode.objects.create(
            track_code=code, status='delivered', owner=self.cli, weight=Decimal(weight),
            delivered_date=D, **kw)

    def _receipt(self, specs, status='pending'):
        """specs: [(code, weight, track_kwargs)] → чек ключа (cli, D, pp) с позициями."""
        r = Receipt.objects.create(owner=self.cli, created_at=D, status=status,
                                   pickup=self.pp, pickup_point=str(self.pp), price_per_kg=RATE)
        for code, weight, kw in specs:
            w = Decimal(weight)
            ReceiptItem.objects.create(receipt=r, track_code=self._track(code, weight, **kw),
                                       weight=w, item_rate=RATE, item_price=w * RATE)
        items = list(r.items.all())
        r.total_weight = sum((i.weight for i in items), Decimal('0'))
        r.total_price = sum((i.item_price for i in items), Decimal('0'))
        r._allow_content_update = True
        r.save(update_fields=['total_weight', 'total_price'])
        return r

    def _item(self, code):
        return ReceiptItem.objects.get(track_code__track_code=code)


class TakeDeliveryDetachTests(Base):
    """Водитель взял не все посылки чека — невзятые уходят в pending-чек."""

    def setUp(self):
        super().setUp()
        self.client = Client()
        self.client.login(username='drv', password='p')
        # T3 ждёт переноса ПВЗ — водитель его не берёт
        self.receipt = self._receipt([
            ('T1', '1.000', {}),
            ('T2', '2.000', {}),
            ('T3', '1.500', {'needs_pickup_reschedule': True}),
        ])

    def _take(self, receipt_numbers):
        return self.client.post(reverse('take_delivery'), {
            'pickup_id': str(self.pp.id),
            'scanned_receipts': json.dumps(receipt_numbers),
        })

    def test_untaken_item_moves_to_new_pending_receipt(self):
        self._take([self.receipt.receipt_number])

        old = Receipt.objects.get(pk=self.receipt.pk)
        self.assertEqual(old.status, 'in_delivery')
        self.assertEqual(sorted(old.items.values_list('track_code__track_code', flat=True)),
                         ['T1', 'T2'])
        self.assertEqual(old.total_price, Decimal('6000'))
        self.assertEqual(old.total_weight, Decimal('3.000'))
        self.assertFalse(old.needs_attention)

        item3 = self._item('T3')
        new = item3.receipt
        self.assertNotEqual(new.pk, old.pk)
        self.assertEqual(new.status, 'pending')
        self.assertEqual((new.owner_id, new.created_at, new.pickup_id),
                         (self.cli.id, D, self.pp.id))
        self.assertNotEqual(new.receipt_number, old.receipt_number)
        self.assertTrue(new.receipt_number.startswith('IC-'))
        self.assertTrue(ReceiptQrCode.objects.filter(code=new.receipt_number, receipt=new).exists())
        self.assertEqual(new.total_price, Decimal('3000'))
        self.assertEqual(new.total_weight, Decimal('1.500'))
        # Цена позиции при выносе не меняется
        self.assertEqual((item3.item_rate, item3.item_price), (RATE, Decimal('3000')))
        # Пометка «не принят в доставку» — на чеке, где посылка теперь лежит
        self.assertTrue(new.needs_attention)
        self.assertEqual(new.attention_reason, 'Не принят в доставку Доставщиком')

    def test_detached_paid_item_keeps_payment(self):
        item3 = self._item('T3')
        record_payment([(item3, Decimal('3000'))], method=CARD)

        self._take([self.receipt.receipt_number])

        item3.refresh_from_db()
        new = item3.receipt
        self.assertNotEqual(new.pk, self.receipt.pk)
        self.assertEqual(list(item3.payments.values_list('amount', flat=True)), [Decimal('3000')])
        self.assertEqual(amount_due(new), Decimal('0'))
        self.assertTrue(new.is_paid)
        self.assertIsNotNone(new.paid_at)

        old = Receipt.objects.get(pk=self.receipt.pk)
        self.assertEqual(amount_due(old), Decimal('6000'))
        self.assertFalse(old.is_paid)

    def test_no_item_taken_keeps_receipt_pending(self):
        TrackCode.objects.filter(track_code__in=['T1', 'T2']).update(needs_pickup_reschedule=True)
        before = set(Receipt.objects.values_list('pk', flat=True))

        self._take([self.receipt.receipt_number])

        self.receipt.refresh_from_db()
        self.assertEqual(self.receipt.status, 'pending')
        self.assertEqual(self.receipt.items.count(), 3)
        self.assertEqual(set(Receipt.objects.values_list('pk', flat=True)), before)

    def test_detached_receipt_survives_pending_merge(self):
        item3 = self._item('T3')
        record_payment([(item3, Decimal('3000'))], method=CARD)
        self._take([self.receipt.receipt_number])
        item3.refresh_from_db()
        detached = item3.receipt

        # Второй pending-чек того же ключа (например, приход догнал) — дубль ключа
        dupe = Receipt.objects.create(owner=self.cli, created_at=D, status='pending',
                                      pickup=self.pp, pickup_point=str(self.pp), price_per_kg=RATE)
        ReceiptItem.objects.create(receipt=dupe, track_code=self._track('T4'),
                                   weight=Decimal('1.000'), item_rate=RATE, item_price=RATE)

        sync_pending_receipts_safely(self.cli)

        item3.refresh_from_db()
        item4 = self._item('T4')
        self.assertEqual(item3.receipt_id, item4.receipt_id)
        merged = item3.receipt
        self.assertEqual(Receipt.objects.filter(owner=self.cli, status='pending').count(), 1)
        self.assertIn(merged.pk, (detached.pk, dupe.pk))
        self.assertEqual(list(item3.payments.values_list('amount', flat=True)), [Decimal('3000')])
        self.assertEqual(ReceiptItemPayment.objects.count(), 1)
        self.assertEqual(merged.total_price, Decimal('5000'))
        self.assertEqual(amount_due(merged), Decimal('2000'))
        self.assertFalse(merged.is_paid)  # в чеке появилась неоплаченная позиция


class TakeDeliveryAtomicTests(Base):
    """Взятие в доставку и вынос невзятых позиций — одна транзакция: сбой выноса
    не оставляет чек «в доставке» с невзятой посылкой внутри."""

    def setUp(self):
        super().setUp()
        self.client = Client()
        self.client.login(username='drv', password='p')
        self.receipt = self._receipt([
            ('T1', '1.000', {}),
            ('T2', '2.000', {}),
            ('T3', '1.500', {'needs_pickup_reschedule': True}),
        ])

    def _take(self, receipt_numbers):
        return self.client.post(reverse('take_delivery'), {
            'pickup_id': str(self.pp.id),
            'scanned_receipts': json.dumps(receipt_numbers),
        })

    def test_detach_failure_rolls_back_take_into_delivery(self):
        from unittest import mock
        from myprofile.receipt_lifecycle import ReceiptLifecycleError
        with mock.patch('myprofile.views.delivery.detach_items',
                        side_effect=ReceiptLifecycleError('сбой выноса')):
            self._take([self.receipt.receipt_number])

        self.receipt.refresh_from_db()
        self.assertEqual(self.receipt.status, 'pending')
        self.assertIsNone(self.receipt.delivery_id)
        self.assertEqual(self.receipt.items.count(), 3)

    def test_home_delivery_detach_failure_rolls_back_take_into_delivery(self):
        from unittest import mock
        from myprofile.receipt_lifecycle import ReceiptLifecycleError
        home = PickupPoint.objects.create(address='Дом', premise_name='Home', is_home_delivery=True)
        # T1, T2 — на дом; T3 (без ПВЗ доставки на дом) водитель не берёт
        TrackCode.objects.filter(track_code__in=['T1', 'T2']).update(delivery_pickup=home)
        with mock.patch('myprofile.views.delivery.detach_items',
                        side_effect=ReceiptLifecycleError('сбой выноса')):
            self.client.post(reverse('take_delivery'), {'home_client_ids': [str(self.cli.id)]})

        self.receipt.refresh_from_db()
        self.assertEqual(self.receipt.status, 'pending')
        self.assertIsNone(self.receipt.delivery_id)


class DetachItemsTests(Base):
    """detach_items напрямую: вынос части и всех позиций чека."""

    def test_detach_all_items_returns_whole_receipt(self):
        r = self._receipt([('A1', '1.000', {}), ('A2', '1.000', {})], status='accepted_pvz')
        Receipt.objects.filter(pk=r.pk).update(is_accepted_pp=True)
        before = set(Receipt.objects.values_list('pk', flat=True))

        moved = detach_items(list(r.items.all()), reason='Посылки нет', actor=self.driver)

        r.refresh_from_db()
        self.assertEqual(r.status, 'pending')
        self.assertFalse(r.is_accepted_pp)
        self.assertEqual(r.items.count(), 2)
        self.assertEqual(r.total_price, Decimal('4000'))
        self.assertEqual(set(Receipt.objects.values_list('pk', flat=True)), before)
        self.assertEqual({rid.pk for rid in moved.values()}, {r.pk})
        self.assertEqual(set(moved), set(r.items.values_list('pk', flat=True)))

    def test_detach_part_goes_to_existing_pending_receipt_of_key(self):
        frozen = self._receipt([('B1', '1.000', {}), ('B2', '1.000', {})], status='accepted_pvz')
        pending = self._receipt([('B3', '1.000', {})])
        item2 = self._item('B2')
        record_payment([(item2, Decimal('2000'))], method=CARD)

        moved = detach_items([item2], reason='Посылки нет', actor=self.driver)

        self.assertEqual(moved, {item2.pk: pending})
        item2.refresh_from_db()
        self.assertEqual(item2.receipt_id, pending.pk)
        self.assertEqual((item2.item_rate, item2.item_price), (RATE, Decimal('2000')))
        frozen.refresh_from_db()
        pending.refresh_from_db()
        self.assertEqual(frozen.status, 'accepted_pvz')
        self.assertEqual(frozen.total_price, Decimal('2000'))
        self.assertEqual(pending.total_price, Decimal('4000'))
        self.assertEqual(amount_due(pending), Decimal('2000'))
        self.assertFalse(pending.is_paid)
        self.assertEqual(item2.payments.count(), 1)

    def test_detach_from_pending_receipt_is_noop(self):
        r = self._receipt([('C1', '1.000', {}), ('C2', '1.000', {})])
        item = self._item('C2')
        before = set(Receipt.objects.values_list('pk', flat=True))

        moved = detach_items([item], reason='Посылки нет', actor=self.driver)

        self.assertEqual(moved, {item.pk: r})
        self.assertEqual(self._item('C2').receipt_id, r.pk)
        self.assertEqual(set(Receipt.objects.values_list('pk', flat=True)), before)


class MarkItemsMissingViewTests(Base):
    """Действие оператора ПВЗ «Посылки нет» (приёмка/выдача, spec §5.5–5.6).

    Трек возвращается на сортировку ('delivered'), его позиция с оплатами уходит
    в pending-чек — клиент не платит за неё на ПВЗ дважды.
    """
    NOT_ACCEPTED = 'Не принято при приёмке на ПВЗ'

    def setUp(self):
        super().setUp()
        self.worker = User.objects.create_user(username='ppw', password='p')
        UserProfile.objects.create(user=self.worker, phone='3', pickup=self.pp, is_pp_worker=True)
        self.client = Client()
        self.client.login(username='ppw', password='p')
        # Чек принят на ПВЗ при завершении приёмки: M2 физически не было —
        # finish_acceptance ставит треку и чеку одну метку времени.
        self.stamp = timezone.now()
        self.receipt = self._receipt([('M1', '1.000', {}), ('M2', '1.000', {})],
                                     status='accepted_pvz')
        TrackCode.objects.filter(track_code__in=['M1', 'M2']).update(
            status='ready', is_accepted_pp=True, delivery_pickup=self.pp,
            accepted_pp_by=self.worker)
        TrackCode.objects.filter(track_code='M1').update(
            accepted_pp_at=self.stamp - datetime.timedelta(hours=1))
        TrackCode.objects.filter(track_code='M2').update(accepted_pp_at=self.stamp)
        Receipt.objects.filter(pk=self.receipt.pk).update(
            is_accepted_pp=True, needs_attention=True, attention_reason=self.NOT_ACCEPTED,
            attention_pickup=str(self.pp), attention_at=self.stamp)

    def _mark(self, codes, **extra):
        ids = list(TrackCode.objects.filter(track_code__in=codes).values_list('id', flat=True))
        data = {'track_ids': ids, 'next': reverse('attention_required')}
        data.update(extra)
        return self.client.post(reverse('mark_items_missing'), data)

    def test_missing_item_detached_and_track_back_to_delivered(self):
        resp = self._mark(['M2'])

        self.assertRedirects(resp, reverse('attention_required'), fetch_redirect_response=False)
        t2 = TrackCode.objects.get(track_code='M2')
        self.assertEqual(t2.status, 'delivered')
        self.assertFalse(t2.is_accepted_pp)
        self.assertIsNone(t2.accepted_pp_at)
        self.assertIsNone(t2.accepted_pp_by_id)
        self.assertEqual(t2.status_history[-1]['status'], 'delivered')
        self.assertEqual(t2.status_history[-1]['changed_by'], 'ppw')

        item2 = self._item('M2')
        new = item2.receipt
        self.assertNotEqual(new.pk, self.receipt.pk)
        self.assertEqual(new.status, 'pending')
        self.assertEqual((item2.item_rate, item2.item_price), (RATE, Decimal('2000')))

        old = Receipt.objects.get(pk=self.receipt.pk)
        self.assertEqual(old.status, 'accepted_pvz')
        self.assertEqual(list(old.items.values_list('track_code__track_code', flat=True)), ['M1'])
        self.assertEqual(old.total_price, Decimal('2000'))
        # Непринятых треков в чеке не осталось — пометка снята
        self.assertFalse(old.needs_attention)
        # Принятый трек не тронут
        self.assertEqual(TrackCode.objects.get(track_code='M1').status, 'ready')

        msgs = [str(m) for m in get_messages(resp.wsgi_request)]
        self.assertIn('Посылки возвращены на сортировку: 1. Оплата сохранена за посылками.', msgs)

    def test_attention_kept_while_other_unaccepted_tracks_remain(self):
        r = self._receipt([('N1', '1.000', {}), ('N2', '1.000', {}), ('N3', '1.000', {})],
                          status='accepted_pvz')
        TrackCode.objects.filter(track_code__in=['N1', 'N2', 'N3']).update(
            status='ready', is_accepted_pp=True, accepted_pp_at=self.stamp)
        Receipt.objects.filter(pk=r.pk).update(
            needs_attention=True, attention_reason=self.NOT_ACCEPTED, attention_at=self.stamp)

        self._mark(['N2'])

        r.refresh_from_db()
        self.assertTrue(r.needs_attention)
        self.assertEqual(r.attention_reason, self.NOT_ACCEPTED)

    def test_missing_paid_item_not_charged_again(self):
        record_payment([(self._item('M2'), Decimal('2000'))], method=CARD)

        self._mark(['M2'])
        old = Receipt.objects.get(pk=self.receipt.pk)
        issue_to_client([old], self.worker)

        item2 = self._item('M2')
        self.assertFalse(item2.payments.filter(method=ON_ISSUE).exists())
        self.assertEqual(amount_due(item2.receipt), Decimal('0'))
        self.assertTrue(item2.receipt.is_paid)
        # С клиента на ПВЗ взяли только за выданную посылку
        self.assertEqual(
            list(ReceiptItemPayment.objects.filter(method=ON_ISSUE)
                 .values_list('item__track_code__track_code', 'amount')),
            [('M1', Decimal('2000'))])

    def test_missing_item_paid_now_records_on_issue(self):
        self._mark(['M2'], paid_now='1')

        item2 = self._item('M2')
        new = item2.receipt
        self.assertNotEqual(new.pk, self.receipt.pk)
        pays = list(item2.payments.values_list('method', 'amount', 'created_by_id'))
        self.assertEqual(pays, [(ON_ISSUE, Decimal('2000'), self.worker.id)])
        self.assertEqual(amount_due(new), Decimal('0'))
        new.refresh_from_db()
        self.assertTrue(new.is_paid)

        # Посылка доехала позже — при выдаче её чека с клиента больше ничего не берут
        Receipt.objects.filter(pk=new.pk).update(status='accepted_pvz')
        new.refresh_from_db()
        issue_to_client([new], self.worker)
        self.assertEqual(item2.payments.count(), 1)
        self.assertEqual(amount_due(new), Decimal('0'))

    def test_without_paid_now_no_payment_recorded(self):
        self._mark(['M2'])
        self.assertFalse(ReceiptItemPayment.objects.exists())
        self.assertEqual(amount_due(self._item('M2').receipt), Decimal('2000'))

    def test_all_items_missing_returns_receipt_and_leaves_package(self):
        pkg = ExtraditionPackage.objects.create(user=self.cli)
        pkg.receipts.add(self.receipt)

        self._mark(['M1', 'M2'])

        r = Receipt.objects.get(pk=self.receipt.pk)
        self.assertEqual(r.status, 'pending')
        self.assertFalse(r.needs_attention)
        self.assertEqual(r.items.count(), 2)
        self.assertEqual(set(TrackCode.objects.filter(track_code__in=['M1', 'M2'])
                             .values_list('status', flat=True)), {'delivered'})
        # Невыданный пакет больше не выдаст вернувшийся на сортировку чек
        self.assertFalse(pkg.receipts.filter(pk=r.pk).exists())

    def test_track_not_at_pvz_is_skipped(self):
        TrackCode.objects.filter(track_code='M2').update(status='claimed')

        self._mark(['M2'])

        self.assertEqual(TrackCode.objects.get(track_code='M2').status, 'claimed')
        self.assertEqual(self._item('M2').receipt_id, self.receipt.pk)

    def test_forbidden_without_perm(self):
        # Сотрудник со служебным флагом проходит middleware, но прав на
        # приёмку/выдачу у водителя нет — отказ во view.
        self.client.login(username='drv', password='p')
        resp = self._mark(['M2'])
        self.assertEqual(resp.status_code, 403)

        c = Client()
        c.login(username='DET1001', password='p')
        ids = [TrackCode.objects.get(track_code='M2').id]
        self.assertEqual(c.post(reverse('mark_items_missing'), {'track_ids': ids}).status_code, 403)

        self.assertEqual(TrackCode.objects.get(track_code='M2').status, 'ready')
        self.assertEqual(self._item('M2').receipt_id, self.receipt.pk)

    def _other_pickup_user(self, username, **flags):
        other = PickupPoint.objects.create(address='Абая 1', premise_name='PP-B')
        user = User.objects.create_user(username=username, password='p')
        UserProfile.objects.create(user=user, phone='5', pickup=other, **flags)
        c = Client()
        c.login(username=username, password='p')
        return other, c

    def _assert_untouched(self, code='M2'):
        t = TrackCode.objects.get(track_code=code)
        self.assertEqual(t.status, 'ready')
        self.assertTrue(t.is_accepted_pp)
        self.assertEqual(self._item(code).receipt_id, self.receipt.pk)
        self.assertFalse(ReceiptItemPayment.objects.exists())

    def test_operator_of_other_pickup_forbidden(self):
        _other, c = self._other_pickup_user('ppw_b', is_pp_worker=True)
        ids = [TrackCode.objects.get(track_code='M2').id]

        resp = c.post(reverse('mark_items_missing'), {'track_ids': ids, 'paid_now': '1'})

        self.assertEqual(resp.status_code, 403)
        self._assert_untouched()

    def test_mixed_foreign_track_forbids_whole_request(self):
        other, _c = self._other_pickup_user('cli_b')
        foreign = self._receipt([('F1', '1.000', {})], status='accepted_pvz')
        TrackCode.objects.filter(track_code='F1').update(
            status='ready', is_accepted_pp=True, delivery_pickup=other)

        resp = self._mark(['M2', 'F1'])

        self.assertEqual(resp.status_code, 403)
        self._assert_untouched()
        self.assertEqual(TrackCode.objects.get(track_code='F1').status, 'ready')
        self.assertEqual(self._item('F1').receipt_id, foreign.pk)

    def test_staff_can_mark_any_pickup(self):
        _other, c = self._other_pickup_user('stf_b', is_staff=True)
        ids = [TrackCode.objects.get(track_code='M2').id]

        resp = c.post(reverse('mark_items_missing'), {'track_ids': ids})

        self.assertEqual(resp.status_code, 302)
        self.assertEqual(TrackCode.objects.get(track_code='M2').status, 'delivered')
        self.assertNotEqual(self._item('M2').receipt_id, self.receipt.pk)

    def test_track_without_owner_skipped(self):
        TrackCode.objects.filter(track_code='M2').update(owner=None)

        self._mark(['M2'], paid_now='1')

        self._assert_untouched()

    def test_extradition_search_hides_action_for_other_pickup(self):
        pkg = ExtraditionPackage.objects.create(user=self.cli)
        pkg.receipts.add(self.receipt)
        _other, c = self._other_pickup_user('ppw_b2', is_pp_worker=True)

        data = c.get(reverse('extradition_search'), {'barcode': pkg.barcode}).json()

        self.assertEqual({t['track_id'] for t in data['receipts'][0]['tracks']}, {None})

    def test_get_not_allowed(self):
        self.assertEqual(self.client.get(reverse('mark_items_missing')).status_code, 405)

    def test_next_rejects_external_url(self):
        resp = self._mark(['M2'], next='https://evil.example.com/steal')
        self.assertEqual(resp.status_code, 302)
        self.assertNotIn('evil.example.com', resp['Location'])
        self.assertEqual(resp['Location'], reverse('extradition'))

    def test_attention_page_shows_missing_button(self):
        staff = User.objects.create_user(username='stf', password='p')
        UserProfile.objects.create(user=staff, phone='4', pickup=self.pp, is_staff=True)
        c = Client()
        c.login(username='stf', password='p')

        resp = c.get(reverse('attention_required'))

        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, reverse('mark_items_missing'))
        candidates = resp.context['attention_data'][0]['reasons'][0]['clients'][0]['missing_candidates']
        self.assertEqual({(t['code'], t['not_accepted']) for t in candidates},
                         {('M1', False), ('M2', True)})

    def test_extradition_search_exposes_missing_action(self):
        pkg = ExtraditionPackage.objects.create(user=self.cli)
        pkg.receipts.add(self.receipt)
        record_payment([(self._item('M1'), Decimal('500'))], method=CARD)

        data = self.client.get(reverse('extradition_search'), {'barcode': pkg.barcode}).json()

        tracks = {t['track_code']: t for t in data['receipts'][0]['tracks']}
        self.assertEqual(tracks['M2']['track_id'], TrackCode.objects.get(track_code='M2').id)
        self.assertEqual(tracks['M1']['due'], 1500)
        self.assertEqual(tracks['M2']['due'], 2000)

        # Выданный пакет — действия «Посылки нет» нет
        ExtraditionPackage.objects.filter(pk=pkg.pk).update(is_issued=True)
        data = self.client.get(reverse('extradition_search'), {'barcode': pkg.barcode}).json()
        self.assertEqual({t['track_id'] for t in data['receipts'][0]['tracks']}, {None})
