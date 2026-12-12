"""Тесты клиентских чеков (customer_paycheks): список, генерация, печать, оплата."""
import re
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from myprofile.models import GlobalSettings, Receipt, ReceiptItem, TrackCode
from register.models import PickupPoint, UserProfile

User = get_user_model()


class CustomerPaychecksTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.pp = PickupPoint.objects.create(
            address='A', premise_name='PP', payment_link='https://pay.example/x',
        )
        cls.user = User.objects.create_user(username='CLI', password='p', first_name='Иван')
        UserProfile.objects.create(user=cls.user, phone='1', pickup=cls.pp)
        GlobalSettings.objects.create(price_per_kg=Decimal('1000'))

    def setUp(self):
        self.client = Client()
        self.client.login(username='CLI', password='p')

    def _receipt_with_item(self, weight='2.000'):
        receipt = Receipt.objects.create(
            owner=self.user, total_weight=Decimal(weight), total_price=Decimal('2000'),
            price_per_kg=Decimal('1000'), pickup_point='PP',
        )
        track = TrackCode.objects.create(
            track_code=f'PC{receipt.id}', status='ready', owner=self.user,
            weight=Decimal(weight),
        )
        ReceiptItem.objects.create(receipt=receipt, track_code=track,
                                   weight=Decimal(weight), item_rate=Decimal('1000'),
                                   item_price=Decimal('2000'))
        return receipt

    def test_delivered_posts_renders_with_computed_fields(self):
        self._receipt_with_item()
        resp = self.client.get(reverse('delivered_posts'))
        self.assertEqual(resp.status_code, 200)
        receipt = resp.context['receipts'][0]
        self.assertEqual(receipt.computed_weight, Decimal('2.000'))
        self.assertEqual(receipt.computed_price, Decimal('2000'))
        self.assertEqual(resp.context['payment_link'], 'https://pay.example/x')

    def test_generate_daily_receipt_creates_and_redirects(self):
        TrackCode.objects.create(
            track_code='GEN1', status='ready', owner=self.user,
            weight=Decimal('3.000'), delivered_date=timezone.localdate(),
        )
        resp = self.client.get(reverse('generate_receipt'))
        self.assertRedirects(resp, reverse('delivered_posts'))
        self.assertTrue(Receipt.objects.filter(owner=self.user).exists())

    def test_generate_daily_receipt_no_tracks(self):
        resp = self.client.get(reverse('generate_receipt'))
        self.assertRedirects(resp, reverse('delivered_posts'))
        self.assertFalse(Receipt.objects.filter(owner=self.user).exists())

    def test_print_receipt_renders(self):
        receipt = self._receipt_with_item()
        resp = self.client.get(reverse('print_receipt', args=[receipt.id]))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['total_weight'], Decimal('2.000'))
        self.assertIn('Иван', resp.context['owner_name'])

    def test_print_other_user_receipt_404(self):
        other = User.objects.create_user(username='OTH', password='p')
        receipt = Receipt.objects.create(owner=other, total_weight=0, total_price=0)
        resp = self.client.get(reverse('print_receipt', args=[receipt.id]))
        self.assertEqual(resp.status_code, 404)

    def test_pay_receipt_redirects_noop(self):
        receipt = self._receipt_with_item()
        resp = self.client.post(reverse('pay_receipt', args=[receipt.id]))
        self.assertRedirects(resp, reverse('delivered_posts'))

    def test_receipt_list_redirects(self):
        resp = self.client.get(reverse('receipt_list'))
        self.assertRedirects(resp, reverse('delivered_posts'))



@override_settings(EPAY_ENABLED=True, FREEDOM_ENABLED=False)
class ClientCardPaymentButtonTests(TestCase):
    """Кнопка «Оплатить» в «Чеках» — только когда чек ушёл в доставку (spec §5.4)."""
    HINT = 'Оплата станет доступна после отправки чека на ПВЗ.'

    def setUp(self):
        GlobalSettings.objects.create(price_per_kg=Decimal('1000'))
        self.user = User.objects.create_user(username='CLIPAY', password='p')
        self.client.login(username='CLIPAY', password='p')
        self.receipt = Receipt.objects.create(
            owner=self.user, total_weight=Decimal('2.000'), total_price=Decimal('2000'),
            price_per_kg=Decimal('1000'))
        self.item = ReceiptItem.objects.create(
            receipt=self.receipt, track_code_str='PAYBTN1', weight=Decimal('2.000'),
            item_rate=Decimal('1000'), item_price=Decimal('2000'))
        self.pay_url = reverse('payment_choose', args=[self.receipt.id])

    def _set_status(self, status):
        Receipt.objects.filter(pk=self.receipt.pk).update(status=status)

    def _amount_to_pay(self, resp):
        """Цифры суммы в строке «К оплате: … ₸»."""
        html = resp.content.decode()
        start = html.index('К оплате')
        fragment = re.sub(r'<[^>]+>', '', html[start:html.index('₸', start)])
        return ''.join(ch for ch in fragment if ch.isdigit())

    def test_pending_receipt_has_no_pay_link(self):
        resp = self.client.get(reverse('delivered_posts'))
        self.assertNotContains(resp, self.pay_url)
        self.assertContains(resp, self.HINT)

    def test_in_delivery_receipt_has_pay_link(self):
        self._set_status('in_delivery')
        resp = self.client.get(reverse('delivered_posts'))
        self.assertContains(resp, self.pay_url)
        self.assertNotContains(resp, self.HINT)

    def test_claimed_receipt_has_no_pay_block(self):
        self._set_status('claimed')
        resp = self.client.get(reverse('delivered_posts'))
        self.assertNotContains(resp, self.pay_url)
        self.assertNotContains(resp, self.HINT)

    def test_amount_to_pay_is_amount_due_after_partial_payment(self):
        from myprofile.models import ReceiptItemPayment
        from myprofile.receipt_money import record_payment
        record_payment([(self.item, Decimal('500'))], method=ReceiptItemPayment.METHOD_MANUAL, note='t')
        self._set_status('in_delivery')
        resp = self.client.get(reverse('delivered_posts'))
        shown = resp.context['receipts'][0]
        self.assertEqual(shown.computed_price, Decimal('2000'))  # сумма чека — без изменений
        self.assertEqual(shown.amount_due, Decimal('1500'))
        self.assertEqual(self._amount_to_pay(resp), '1500')
        self.assertContains(resp, self.pay_url)
