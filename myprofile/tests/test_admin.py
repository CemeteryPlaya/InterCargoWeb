from django.test import TestCase, RequestFactory
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from myprofile.models import TrackCode, Receipt, ReceiptItem
from myprofile.admin import TrackCodeAdmin
from myprofile.forms import MassUpdateTrackForm

User = get_user_model()

class MockSuperUser:
    def has_perm(self, perm):
        return True

class TrackCodeAdminTest(TestCase):
    def setUp(self):
        self.site = AdminSite()
        self.admin = TrackCodeAdmin(TrackCode, self.site)
        self.factory = RequestFactory()
        self.user = User.objects.create_superuser(username='admin', password='password')

        # Create test data
        self.track1 = TrackCode.objects.create(track_code='TRACK1', status='user_added', owner=self.user)
        self.track2 = TrackCode.objects.create(track_code='TRACK2', status='user_added', owner=self.user)
        
        # Create receipt for track1
        self.receipt = Receipt.objects.create(owner=self.user, is_paid=False)
        ReceiptItem.objects.create(receipt=self.receipt, track_code=self.track1)

    def _mock_messages(self, request):
        from django.contrib.messages.storage.fallback import FallbackStorage
        setattr(request, 'session', 'session')
        messages = FallbackStorage(request)
        setattr(request, '_messages', messages)

    def test_mass_update_status_only(self):
        # Prepare POST data simulating the intermediate form submission
        data = {
            'post': 'yes',
            'status': 'warehouse_cn',
            'payment_status': 'no_change',
            '_selected_action': [self.track1.pk, self.track2.pk]
        }
        request = self.factory.post('/admin/myprofile/trackcode/actions/', data)
        request.user = self.user
        self._mock_messages(request)

        # Execute action
        queryset = TrackCode.objects.filter(pk__in=[self.track1.pk, self.track2.pk])
        self.admin.update_status_action(request, queryset)

        # Verify status update
        self.track1.refresh_from_db()
        self.track2.refresh_from_db()
        self.assertEqual(self.track1.status, 'warehouse_cn')
        self.assertEqual(self.track2.status, 'warehouse_cn')
        
        # Verify payment status unchanged
        self.receipt.refresh_from_db()
        self.assertFalse(self.receipt.is_paid)

    def test_mass_update_status_and_payment(self):
        # Prepare POST data simulating the intermediate form submission
        data = {
            'post': 'yes',
            'status': 'delivered',
            'payment_status': 'paid',
            '_selected_action': [self.track1.pk]
        }
        request = self.factory.post('/admin/myprofile/trackcode/actions/', data)
        request.user = self.user
        self._mock_messages(request)

        # Execute action
        queryset = TrackCode.objects.filter(pk__in=[self.track1.pk])
        self.admin.update_status_action(request, queryset)

        # Verify status update
        self.track1.refresh_from_db()
        self.assertEqual(self.track1.status, 'delivered')
        
        # Verify payment status updated
        self.receipt.refresh_from_db()
        self.assertTrue(self.receipt.is_paid)

    def test_mass_update_payment_unpaid(self):
        # Set receipt to paid initially
        self.receipt.is_paid = True
        self.receipt.save()

        data = {
            'post': 'yes',
            'status': 'ready',
            'payment_status': 'not_paid',
            '_selected_action': [self.track1.pk]
        }
        request = self.factory.post('/admin/myprofile/trackcode/actions/', data)
        request.user = self.user
        self._mock_messages(request)

        # Execute action
        queryset = TrackCode.objects.filter(pk__in=[self.track1.pk])
        self.admin.update_status_action(request, queryset)

        # Verify payment status updated
        self.receipt.refresh_from_db()
        self.assertFalse(self.receipt.is_paid)


class ReceiptAdminMoneyReadonlyTest(TestCase):
    def test_receipt_admin_money_fields_readonly(self):
        from decimal import Decimal
        from django.urls import reverse
        from myprofile.admin import ReceiptAdmin
        admin_user = User.objects.create_superuser(username='adm2', password='pw')
        receipt = Receipt.objects.create(
            owner=admin_user, total_price=Decimal('5000'), total_weight=Decimal('2'),
            price_per_kg=Decimal('2500'))
        ma = ReceiptAdmin(Receipt, AdminSite())
        request = RequestFactory().get('/')
        request.user = admin_user
        ro = ma.get_readonly_fields(request, receipt)
        for f in ('total_price', 'total_weight', 'price_per_kg', 'is_paid', 'paid_at'):
            self.assertIn(f, ro)

        self.client.force_login(admin_user)
        url = reverse('admin:myprofile_receipt_change', args=[receipt.pk])
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        form = resp.context['adminform'].form
        data = {k: (v if v is not None else '') for k, v in form.initial.items()}
        data['total_price'] = '1'
        self.client.post(url, data)
        receipt.refresh_from_db()
        self.assertEqual(receipt.total_price, Decimal('5000'))


class TrackCodeAdminPaymentActionTest(TestCase):
    """Массовая отметка оплаты в админке — через оплаты по позициям."""

    def setUp(self):
        from decimal import Decimal
        self.site = AdminSite()
        self.admin = TrackCodeAdmin(TrackCode, self.site)
        self.factory = RequestFactory()
        self.user = User.objects.create_superuser(username='admin3', password='password')
        self.track = TrackCode.objects.create(track_code='PTRACK1', status='ready', owner=self.user,
                                              weight=Decimal('2.000'))
        self.receipt = Receipt.objects.create(owner=self.user)
        self.item = ReceiptItem.objects.create(receipt=self.receipt, track_code=self.track,
                                               item_rate=Decimal('1000'), item_price=Decimal('2000'))

    def _run(self, payment_status):
        from django.contrib.messages.storage.fallback import FallbackStorage
        request = self.factory.post('/admin/', {
            'post': 'yes', 'status': 'ready', 'payment_status': payment_status,
            '_selected_action': [self.track.pk],
        })
        request.user = self.user
        setattr(request, 'session', 'session')
        storage = FallbackStorage(request)
        setattr(request, '_messages', storage)
        self.admin.update_status_action(request, TrackCode.objects.filter(pk=self.track.pk))
        return [str(m) for m in storage]

    def test_admin_paid_records_manual_payment(self):
        from decimal import Decimal
        from myprofile.models import ReceiptItemPayment
        self._run('paid')
        p = ReceiptItemPayment.objects.get()
        self.assertEqual((p.item_id, p.amount, p.method),
                         (self.item.id, Decimal('2000'), ReceiptItemPayment.METHOD_MANUAL))
        self.assertTrue(p.note)
        self.receipt.refresh_from_db()
        self.assertTrue(self.receipt.is_paid)

    def test_admin_paid_on_overpaid_receipt_writes_no_cash_refund(self):
        """«Оплачено» в админке не записывает возврат наличными, которого никто не
        делал: переплата остаётся на позиции, пишутся только положительные оплаты."""
        from decimal import Decimal
        from myprofile.models import ReceiptItemPayment
        from myprofile.receipt_money import overpaid, record_payment
        record_payment([(self.item, Decimal('2500'))], method=ReceiptItemPayment.METHOD_CARD)
        track2 = TrackCode.objects.create(track_code='PTRACK2', status='ready', owner=self.user,
                                          weight=Decimal('1.000'))
        item2 = ReceiptItem.objects.create(receipt=self.receipt, track_code=track2,
                                           item_rate=Decimal('1000'), item_price=Decimal('1000'))

        self._run('paid')

        self.assertFalse(ReceiptItemPayment.objects.filter(amount__lt=0).exists())
        manual = ReceiptItemPayment.objects.get(method=ReceiptItemPayment.METHOD_MANUAL)
        self.assertEqual((manual.item_id, manual.amount), (item2.id, Decimal('1000')))
        self.assertEqual(overpaid(self.receipt), Decimal('500'))
        self.receipt.refresh_from_db()
        self.assertTrue(self.receipt.is_paid)

    def test_admin_not_paid_storno_manual_payment(self):
        from decimal import Decimal
        from myprofile.receipt_money import amount_due
        self._run('paid')
        self._run('not_paid')
        self.receipt.refresh_from_db()
        self.assertFalse(self.receipt.is_paid)
        self.assertEqual(amount_due(self.receipt), Decimal('2000'))

    def test_admin_not_paid_does_not_storno_card(self):
        from decimal import Decimal
        from myprofile.models import ReceiptItemPayment
        from myprofile.receipt_money import record_payment
        record_payment([(self.item, Decimal('2000'))], method=ReceiptItemPayment.METHOD_CARD)
        self.receipt.refresh_from_db()
        self.assertTrue(self.receipt.is_paid)

        msgs = self._run('not_paid')

        self.assertFalse(ReceiptItemPayment.objects.filter(amount__lt=0).exists())
        self.receipt.refresh_from_db()
        self.assertTrue(self.receipt.is_paid)
        self.assertTrue(any(self.receipt.receipt_number in m for m in msgs), msgs)


class ItemPaymentAdminTests(TestCase):
    """Админка оплат по позициям и правка цены оплаченной позиции (spec §5.4a, §5.7)."""

    def setUp(self):
        from decimal import Decimal
        from django.contrib.auth.models import User as U
        from myprofile.models import GlobalSettings, ReceiptItemPayment
        GlobalSettings.objects.create(price_per_kg=Decimal('2000'))
        self.D = Decimal
        self.Pay = ReceiptItemPayment
        self.client_user = U.objects.create_user(username='ADM1001')
        self.su = U.objects.create_superuser(username='root', password='pw')
        self.staff = U.objects.create_user(username='clerk', password='pw', is_staff=True)
        track = TrackCode.objects.create(track_code='ADMT1', status='delivered',
                                         owner=self.client_user, weight=Decimal('2.000'))
        self.receipt = Receipt.objects.create(owner=self.client_user, total_weight=2,
                                              total_price=4000, price_per_kg=2000)
        self.item = ReceiptItem.objects.create(receipt=self.receipt, track_code=track,
                                               weight=Decimal('2.000'),
                                               item_rate=Decimal('2000'), item_price=Decimal('4000'))
        from myprofile.receipt_money import record_payment
        self.pay = record_payment([(self.item, Decimal('4000'))], method='manual')[0]
        self.receipt.refresh_from_db()

    def _req(self, user, data=None):
        from django.contrib.messages.storage.fallback import FallbackStorage
        rf = RequestFactory()
        request = rf.post('/x/', data or {})
        request.user = user
        request.session = 'session'
        request._messages = FallbackStorage(request)
        return request

    def test_payment_admin_is_readonly(self):
        from myprofile.admin import ReceiptItemPaymentAdmin
        from myprofile.models import ReceiptItemPayment
        ma = ReceiptItemPaymentAdmin(ReceiptItemPayment, AdminSite())
        req = self._req(self.su)
        self.assertFalse(ma.has_add_permission(req))
        self.assertFalse(ma.has_change_permission(req, self.pay))
        self.assertFalse(ma.has_delete_permission(req, self.pay))
        self.assertIn('storno_selected', ma.actions)

    def test_storno_action_requires_reason(self):
        from myprofile.admin import ReceiptItemPaymentAdmin
        from myprofile.models import ReceiptItemPayment
        ma = ReceiptItemPaymentAdmin(ReceiptItemPayment, AdminSite())
        qs = ReceiptItemPayment.objects.filter(pk=self.pay.pk)
        resp = ma.storno_selected(self._req(self.su, {'post': 'yes', 'reason': ''}), qs)
        self.assertEqual(resp.status_code, 200)  # форма повторно, без сторно
        self.assertEqual(ReceiptItemPayment.objects.count(), 1)
        self.assertIsNone(ma.storno_selected(
            self._req(self.su, {'post': 'yes', 'reason': 'ошибка кассира'}), qs))
        self.assertEqual(ReceiptItemPayment.objects.count(), 2)
        self.receipt.refresh_from_db()
        self.assertFalse(self.receipt.is_paid)
        # доступ только с finance/edit
        self.assertFalse(ma.has_storno_permission(self._req(self.staff)))
        self.assertTrue(ma.has_storno_permission(self._req(self.su)))

    def _item_form(self, user, data):
        from myprofile.admin import ReceiptItemAdmin
        ma = ReceiptItemAdmin(ReceiptItem, AdminSite())
        req = self._req(user)
        Form = ma.get_form(req, self.item)
        base = {'receipt': self.receipt.pk, 'track_code': self.item.track_code_id,
                'weight': '2.000', 'item_rate': '2000.00'}
        base.update(data)
        return ma, req, Form(base, instance=self.item)

    def test_paid_item_price_edit_requires_reason_and_perm(self):
        from django.contrib.admin.models import LogEntry
        ma, req, form = self._item_form(self.su, {'item_rate': '1500.00'})
        self.assertFalse(form.is_valid())
        self.assertIn('correction_reason', form.errors)

        ma, req, form = self._item_form(self.su, {'item_rate': '2500.00',
                                                  'correction_reason': 'тариф'})
        self.assertTrue(form.is_valid(), form.errors)
        obj = form.save(commit=False)
        ma.save_model(req, obj, form, True)
        self.item.refresh_from_db()
        self.assertEqual(self.item.item_price, self.D('5000'))
        self.receipt.refresh_from_db()
        self.assertEqual(self.receipt.total_price, self.D('5000'))
        self.assertFalse(self.receipt.is_paid)  # доплата 1000
        self.assertTrue(LogEntry.objects.filter(object_id=str(self.item.pk),
                                                change_message__contains='тариф').exists())

        # без права finance/edit поля оплаченной позиции только для чтения
        ma2 = type(ma)(ReceiptItem, AdminSite())
        ro = ma2.get_readonly_fields(self._req(self.staff), self.item)
        for f in ('weight', 'item_rate', 'item_price'):
            self.assertIn(f, ro)

    def test_price_decrease_shows_refund(self):
        from myprofile.receipt_money import overpaid
        ma, req, form = self._item_form(self.su, {'item_rate': '1500.00',
                                                  'correction_reason': 'скидка'})
        self.assertTrue(form.is_valid(), form.errors)
        ma.save_model(req, form.save(commit=False), form, True)
        self.receipt.refresh_from_db()
        self.assertEqual(overpaid(self.receipt), self.D('1000'))
        self.assertTrue(self.receipt.is_paid)
