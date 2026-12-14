"""Tests for finance_summary view (R2 refactored)."""
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, Client
from django.urls import reverse
from django.utils import timezone

from myprofile.models import Receipt
from register.models import PickupPoint, UserProfile


User = get_user_model()


class FinanceSummaryAccessTests(TestCase):
    """Проверяем матрицу доступа к /finance/."""

    @classmethod
    def setUpTestData(cls):
        cls.url = reverse('finance_summary')

        cls.plain = User.objects.create_user(username='plain_f', password='p')
        UserProfile.objects.create(user=cls.plain, phone='1')

        cls.staff = User.objects.create_user(username='staff_f', password='p')
        UserProfile.objects.create(user=cls.staff, phone='2', is_staff=True)

        cls.driver = User.objects.create_user(username='driver_f', password='p')
        UserProfile.objects.create(user=cls.driver, phone='3', is_driver=True)

        cls.acc = User.objects.create_user(username='acc_f', password='p')
        UserProfile.objects.create(user=cls.acc, phone='4', is_accountant=True)

        cls.super_ = User.objects.create_superuser(
            username='super_f', password='p', email='s@e.com'
        )

    def _get_as(self, user):
        c = Client()
        c.force_login(user)
        return c.get(self.url)

    def test_unauthenticated_redirects(self):
        resp = Client().get(self.url)
        self.assertEqual(resp.status_code, 302)

    def test_plain_user_forbidden(self):
        self.assertEqual(self._get_as(self.plain).status_code, 403)

    def test_staff_allowed(self):
        self.assertEqual(self._get_as(self.staff).status_code, 200)

    def test_driver_allowed(self):
        self.assertEqual(self._get_as(self.driver).status_code, 200)

    def test_accountant_allowed(self):
        self.assertEqual(self._get_as(self.acc).status_code, 200)

    def test_superuser_allowed(self):
        self.assertEqual(self._get_as(self.super_).status_code, 200)


class FinanceSummaryAggregationTests(TestCase):
    """Проверяем что агрегация возвращает корректные суммы за выбранный день."""

    @classmethod
    def setUpTestData(cls):
        cls.pp = PickupPoint.objects.create(address='Test Street', premise_name='PP1')
        cls.acc = User.objects.create_user(username='acc_agg', password='p')
        UserProfile.objects.create(user=cls.acc, phone='99', is_accountant=True)

        cls.d = date(2025, 6, 15)
        # 3 чека за день: 2 оплаченных, 1 нет
        Receipt.objects.create(
            created_at=cls.d, total_price=Decimal('1000'), total_weight=Decimal('2.0'),
            is_paid=True, pickup_point=str(cls.pp), receipt_number='R1',
        )
        Receipt.objects.create(
            created_at=cls.d, total_price=Decimal('500'), total_weight=Decimal('1.0'),
            is_paid=True, pickup_point=str(cls.pp), receipt_number='R2',
        )
        Receipt.objects.create(
            created_at=cls.d, total_price=Decimal('300'), total_weight=Decimal('0.5'),
            is_paid=False, pickup_point=str(cls.pp), receipt_number='R3',
        )
        # Чек в другой день — не должен попасть
        Receipt.objects.create(
            created_at=date(2025, 6, 14), total_price=Decimal('9999'),
            total_weight=Decimal('5.0'), is_paid=True,
            pickup_point=str(cls.pp), receipt_number='R_OTHER',
        )

    def test_daily_totals_match_receipts(self):
        c = Client()
        c.force_login(self.acc)
        resp = c.get(reverse('finance_summary'), {'mode': 'daily', 'date': self.d.isoformat()})
        self.assertEqual(resp.status_code, 200)
        totals = resp.context['totals']
        self.assertEqual(totals['total_receipts'], 3)
        self.assertEqual(totals['total_amount'], Decimal('1800'))
        self.assertEqual(totals['paid_amount'], Decimal('1500'))
        self.assertEqual(totals['unpaid_amount'], Decimal('300'))
        self.assertEqual(totals['paid_count'], 2)
        self.assertEqual(totals['unpaid_count'], 1)

    def test_monthly_mode_renders(self):
        c = Client()
        c.force_login(self.acc)
        resp = c.get(reverse('finance_summary'), {'mode': 'monthly', 'month': '2025-06'})
        self.assertEqual(resp.status_code, 200)
        totals = resp.context['totals']
        # Оба дня входят в месяц: 1000+500+300+9999 = 11799
        self.assertEqual(totals['total_amount'], Decimal('11799'))
        self.assertEqual(totals['total_receipts'], 4)

    def test_invalid_date_falls_back_to_today(self):
        c = Client()
        c.force_login(self.acc)
        resp = c.get(reverse('finance_summary'), {'mode': 'daily', 'date': 'not-a-date'})
        self.assertEqual(resp.status_code, 200)

    def test_invalid_month_falls_back(self):
        c = Client()
        c.force_login(self.acc)
        resp = c.get(reverse('finance_summary'), {'mode': 'monthly', 'month': 'garbage'})
        self.assertEqual(resp.status_code, 200)

    def test_out_of_range_month_and_year_fall_back(self):
        """2026-13, 0000-01 и год 99999 раньше роняли страницу 500 на date()."""
        c = Client()
        c.force_login(self.acc)
        today = timezone.localdate()
        for month in ('2026-13', '2026-00', '0000-01', '99999-01'):
            resp = c.get(reverse('finance_summary'), {'mode': 'monthly', 'month': month})
            self.assertEqual(resp.status_code, 200, month)
            self.assertEqual(resp.context['selected_month'], today.strftime('%Y-%m'), month)
        for year in ('0', '99999'):
            resp = c.get(reverse('finance_summary'), {'mode': 'yearly', 'year': year})
            self.assertEqual(resp.status_code, 200, year)
            self.assertEqual(resp.context['selected_year'], str(today.year), year)


class FinanceSummaryTracksAndTopTests(TestCase):
    """Треки/вес из Китая, итоги таблиц, годовой режим и топ клиентов."""

    @classmethod
    def setUpTestData(cls):
        from myprofile.models import ReceiptItem, TrackCode

        cls.pp = PickupPoint.objects.create(address='Top Street', premise_name='PP2')
        cls.acc = User.objects.create_user(username='acc_top', password='p')
        UserProfile.objects.create(user=cls.acc, phone='98', is_accountant=True)
        cls.big = User.objects.create_user(username='BIG1', password='p', first_name='Big', last_name='Client')
        cls.small = User.objects.create_user(username='SMALL1', password='p')

        cls.d = date(2025, 6, 15)
        cls.r_big = Receipt.objects.create(
            owner=cls.big, created_at=cls.d, total_price=Decimal('3000'),
            total_weight=Decimal('3.000'), pickup_point=str(cls.pp), receipt_number='T1',
        )
        cls.r_small = Receipt.objects.create(
            owner=cls.small, created_at=cls.d, total_price=Decimal('5000'),
            total_weight=Decimal('1.000'), pickup_point=str(cls.pp), receipt_number='T2',
        )
        # Другой месяц того же года
        Receipt.objects.create(
            owner=cls.small, created_at=date(2025, 3, 2), total_price=Decimal('700'),
            total_weight=Decimal('0.500'), pickup_point=str(cls.pp), receipt_number='T3',
        )
        cn = TrackCode.objects.create(track_code='CNTOP1', status='claimed', owner=cls.big,
                                      weight=Decimal('2.000'), date_shipped_cn=date(2025, 6, 1))
        no_cn = TrackCode.objects.create(track_code='NOCN1', status='claimed', owner=cls.big,
                                         weight=Decimal('1.000'))
        cn2 = TrackCode.objects.create(track_code='CNTOP2', status='claimed', owner=cls.small,
                                       weight=Decimal('1.000'), date_shipped_cn=date(2025, 6, 2))
        ReceiptItem.objects.create(receipt=cls.r_big, track_code=cn, weight=Decimal('2.000'))
        ReceiptItem.objects.create(receipt=cls.r_big, track_code=no_cn, weight=Decimal('1.000'))
        ReceiptItem.objects.create(receipt=cls.r_small, track_code=cn2, weight=Decimal('1.000'))

    def _get(self, **params):
        c = Client()
        c.force_login(self.acc)
        resp = c.get(reverse('finance_summary'), params)
        self.assertEqual(resp.status_code, 200)
        return resp

    def test_daily_track_totals(self):
        totals = self._get(mode='daily', date=self.d.isoformat()).context['totals']
        self.assertEqual(totals['total_tracks'], 3)
        self.assertEqual(totals['cn_tracks'], 2)
        self.assertEqual(totals['cn_weight'], Decimal('3.000'))
        self.assertEqual(totals['total_weight'], Decimal('4.000'))

    def test_by_pickup_has_totals_row(self):
        ctx = self._get(mode='daily', date=self.d.isoformat()).context
        self.assertEqual(ctx['by_pickup_totals']['total_weight'], Decimal('4.000'))
        self.assertEqual(ctx['by_pickup_totals']['total_tracks'], 3)

    def test_monthly_daily_rows_have_cn_stats_and_totals(self):
        ctx = self._get(mode='monthly', month='2025-06').context
        row = next(r for r in ctx['daily_rows'] if r['created_at'] == self.d)
        self.assertEqual(row['total_tracks'], 3)
        self.assertEqual(row['cn_tracks'], 2)
        self.assertEqual(row['cn_weight'], Decimal('3.000'))
        self.assertEqual(ctx['daily_rows_totals']['total_weight'], Decimal('4.000'))
        self.assertContains(self._get(mode='monthly', month='2025-06'), 'Итого')

    def test_last_12_months_table_has_no_month_total(self):
        # «Итого» только у ПВЗ и у дней месяца; таблица 12 месяцев не подхватывает итог страницы
        resp = self._get(mode='monthly', month='2025-06')
        self.assertContains(resp, 'py-3">Итого</td>', count=2)

    def test_pickup_param_is_escaped_in_row_onclick(self):
        resp = self._get(mode='monthly', month='2025-06', pickup="1';alert(1)//")
        self.assertNotContains(resp, "&pickup=1&#x27;;alert")
        self.assertNotContains(resp, "&pickup=1';alert")
        self.assertEqual(resp.context['selected_pickup'], '')

    def test_top_clients_by_weight_and_amount(self):
        ctx = self._get(mode='daily', date=self.d.isoformat()).context
        self.assertEqual(ctx['top_by_weight'][0]['owner__username'], 'BIG1')
        self.assertEqual(ctx['top_by_amount'][0]['owner__username'], 'SMALL1')

    def test_yearly_mode(self):
        resp = self._get(mode='yearly', year='2025')
        ctx = resp.context
        self.assertEqual(ctx['totals']['total_receipts'], 3)
        self.assertEqual(len(ctx['monthly_rows']), 2)
        self.assertEqual(ctx['monthly_rows_totals']['total_amount'], Decimal('8700'))
        # За год SMALL1 обгоняет по сумме: 5000 + 700
        self.assertEqual(ctx['top_by_amount'][0]['total_amount'], Decimal('5700'))
        self.assertContains(resp, 'Топ-20')

    def test_yearly_invalid_year_falls_back(self):
        self._get(mode='yearly', year='abc')


class FinanceSummaryPresentationTests(TestCase):
    """Подача страницы: читаемый период, пустая таблица водителя, карточки водителя."""

    @classmethod
    def setUpTestData(cls):
        cls.acc = User.objects.create_user(username='acc_pres', password='p')
        UserProfile.objects.create(user=cls.acc, phone='71', is_accountant=True)
        cls.driver = User.objects.create_user(username='drv_pres', password='p')
        UserProfile.objects.create(user=cls.driver, phone='72', is_driver=True)

    def _get(self, user, **params):
        c = Client()
        c.force_login(user)
        resp = c.get(reverse('finance_summary'), params)
        self.assertEqual(resp.status_code, 200)
        return resp

    def test_monthly_period_label_is_human_readable(self):
        resp = self._get(self.acc, mode='monthly', month='2026-03')
        self.assertEqual(resp.context['period_label'], 'март 2026')
        self.assertContains(resp, 'По дням за март 2026')
        self.assertNotContains(resp, 'за 2026-03')

    def test_driver_empty_table_has_no_header(self):
        resp = self._get(self.driver, mode='daily')
        self.assertContains(resp, 'Нет доставок за выбранный период')
        self.assertNotContains(resp, 'Посылок</th>')

    def test_driver_cards_two_in_row_on_phone(self):
        resp = self._get(self.driver, mode='daily')
        self.assertContains(resp, 'grid grid-cols-2 md:grid-cols-3')
        self.assertContains(resp, 'col-span-2 md:col-span-1')
