"""Тесты склада ПВЗ (warehouse): выдача, ячейки, инвентаризация, поиск по чеку."""
import json
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from myprofile.models import (
    Extradition, ExtraditionPackage, Receipt, ReceiptItem, StorageCell, TrackCode,
)
from register.models import PickupPoint, UserProfile

User = get_user_model()


class WarehouseBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.pp = PickupPoint.objects.create(address='A', premise_name='PP')
        cls.worker = User.objects.create_user(username='whw', password='p')
        UserProfile.objects.create(user=cls.worker, phone='1', pickup=cls.pp, is_pp_worker=True)
        cls.cli = User.objects.create_user(username='WHC', password='p')
        UserProfile.objects.create(user=cls.cli, phone='2', pickup=cls.pp)

    def _cell_with_track(self, cell_number='1'):
        cell = StorageCell.objects.create(pickup_point=self.pp, cell_number=cell_number, user=self.cli)
        track = TrackCode.objects.create(
            track_code=f'WH{cell.id}', status='ready', owner=self.cli,
            weight=Decimal('2.000'), is_accepted_pp=True, delivery_pickup=self.pp,
        )
        receipt = Receipt.objects.create(
            owner=self.cli, status='accepted_pvz', price_per_kg=Decimal('1000'),
            total_weight=Decimal('2.000'), total_price=Decimal('2000'),
        )
        ReceiptItem.objects.create(receipt=receipt, track_code=track, weight=Decimal('2.000'))
        return cell, track, receipt


class WarehouseViewTests(WarehouseBase):
    def test_worker_ok(self):
        c = Client()
        c.login(username='whw', password='p')
        self.assertEqual(c.get(reverse('warehouse')).status_code, 200)

    def test_client_forbidden(self):
        c = Client()
        c.login(username='WHC', password='p')
        self.assertEqual(c.get(reverse('warehouse')).status_code, 403)

    def test_inventory_ok(self):
        c = Client()
        c.login(username='whw', password='p')
        self.assertEqual(c.get(reverse('warehouse_inventory')).status_code, 200)


class WarehouseAbLayoutTests(WarehouseBase):
    """A/B-чистка склада: кнопки описи/инвентаризации, без дублей ПВЗ и «вес»."""

    def setUp(self):
        self.c = Client()
        self.c.login(username='whw', password='p')

    def test_inventory_buttons_renamed(self):
        html = self.c.get(reverse('warehouse')).content.decode()
        self.assertIn('Опись для печати', html)
        self.assertNotIn('Инвентаризация склада', html)
        self.assertNotIn('Инвентаризация (сканирование)', html)

    def test_no_weight_caption_under_kg(self):
        self._cell_with_track()
        html = self.c.get(reverse('warehouse')).content.decode()
        self.assertIn('2.00 кг', html.replace(',', '.'))
        self.assertNotIn('text-gray-400">вес<', html)

    def test_pickup_subtitle_only_without_selector(self):
        # Сотрудник ПВЗ без списка — подзаголовок единственное указание ПВЗ
        html = self.c.get(reverse('warehouse')).content.decode()
        self.assertIn('<p class="text-gray-500 mt-1">', html)
        staff = User.objects.create_user(username='whs', password='p')
        UserProfile.objects.create(user=staff, phone='3', pickup=self.pp, is_staff=True)
        c = Client()
        c.login(username='whs', password='p')
        html = c.get(reverse('warehouse')).content.decode()
        self.assertIn('id="pickup-select"', html)
        self.assertNotIn('<p class="text-gray-500 mt-1">', html)

    def test_inventory_print_has_no_arrivals_count_column(self):
        self._cell_with_track()
        html = self.c.get(reverse('warehouse_inventory')).content.decode()
        self.assertNotIn('>Приходов<', html)
        self.assertIn('Даты приходов', html)

    def test_reassign_without_repeated_hints(self):
        html = self.c.get(reverse('warehouse_reassign', args=[self.pp.id])).content.decode()
        self.assertNotIn('Выберите клиента из списка и укажите номер ячейки', html)
        self.assertNotIn('Отсканируйте QR-код чека', html)
        self.assertEqual(html.count('Ячейка назначится автоматически.'), 2)


class WarehouseIssueTests(WarehouseBase):
    def setUp(self):
        self.client = Client()
        self.client.login(username='whw', password='p')

    def test_no_cell_id(self):
        resp = self.client.post(reverse('warehouse_issue_to_client'), {})
        self.assertRedirects(resp, reverse('warehouse'))

    def test_issue_claims_tracks_and_deletes_cell(self):
        cell, track, receipt = self._cell_with_track()
        resp = self.client.post(reverse('warehouse_issue_to_client'), {'cell_id': cell.id})
        self.assertRedirects(resp, reverse('warehouse'))
        track.refresh_from_db()
        self.assertEqual(track.status, 'claimed')
        self.assertFalse(StorageCell.objects.filter(id=cell.id).exists())
        self.assertTrue(Extradition.objects.filter(user=self.cli).exists())

    def test_not_arrived_creates_return_request(self):
        # NB: вопреки docstring, статус трека НЕ меняется. Создаётся заявка
        # на возврат — чек флагуется needs_attention='Возвращено со склада ПВЗ',
        # а сам возврат подтверждается отдельно (confirm_return_to_sorting).
        cell, track, receipt = self._cell_with_track(cell_number='2')
        resp = self.client.post(reverse('warehouse_not_arrived'), {'cell_id': cell.id})
        self.assertRedirects(resp, reverse('warehouse'))
        track.refresh_from_db()
        receipt.refresh_from_db()
        self.assertEqual(track.status, 'ready')  # не изменился
        self.assertTrue(receipt.needs_attention)
        self.assertEqual(receipt.attention_reason, 'Возвращено со склада ПВЗ')


class WarehouseIssueMoneyTests(WarehouseBase):
    """Склад ПВЗ: оператор видит «К оплате»; выдача не пишет возврат наличными —
    переплата остаётся, чек «Требует внимания» (чек всё равно выдан)."""

    def setUp(self):
        self.client = Client()
        self.client.login(username='whw', password='p')

    def _priced_cell(self, price='2000', paid='0'):
        from myprofile.models import ReceiptItemPayment
        from myprofile.receipt_money import record_payment
        cell, track, receipt = self._cell_with_track()
        item = receipt.items.get()
        ReceiptItem.objects.filter(pk=item.pk).update(item_price=Decimal(price))
        if Decimal(paid):
            record_payment([(item, Decimal(paid))], method=ReceiptItemPayment.METHOD_CARD)
        return cell, track, receipt, item

    def test_page_shows_amount_due(self):
        self._priced_cell(paid='1500')
        html = self.client.get(reverse('warehouse')).content.decode()
        self.assertIn('К оплате: 500 тг', html)
        self.assertIn('data-amount-due="500"', html)
        self.assertIn('Оплачено картой: 1500 тг', html)

    def test_issue_keeps_overpaid_and_flags_attention(self):
        from myprofile.models import ReceiptItemPayment
        cell, track, receipt, item = self._priced_cell(price='2000', paid='2500')

        self.client.post(reverse('warehouse_issue_to_client'), {'cell_id': cell.id})

        self.assertFalse(ReceiptItemPayment.objects.filter(amount__lt=0).exists())
        receipt.refresh_from_db()
        self.assertEqual(receipt.status, 'claimed')
        self.assertTrue(receipt.needs_attention)
        self.assertEqual(receipt.attention_reason, 'Переплата 500 ₸ — вернуть клиенту')

    def _rendered_js(self):
        """(onclick-тела, inline-скрипты) отрендеренной страницы склада."""
        import html as html_lib
        import re
        self._priced_cell(paid='1500')
        page = self.client.get(reverse('warehouse')).content.decode()
        onclicks = [html_lib.unescape(m) for m in re.findall(r'onclick="([^"]*)"', page)]
        scripts = [m for m in re.findall(r'<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>', page, re.S)]
        return onclicks, scripts

    def test_issue_confirms_are_single_line_js(self):
        """Строка в confirm(...) без «сырого» перевода строки — иначе SyntaxError:
        onclick не компилируется (форма уходит без подтверждения), а весь
        inline-скрипт (быстрая выдача, ячейки) перестаёт работать."""
        onclicks, scripts = self._rendered_js()
        issue = [o for o in onclicks if 'Подтвердить выдачу клиенту' in o]
        self.assertEqual(len(issue), 1)
        self.assertRegex(issue[0], r"\Areturn confirm\('[^\n]*'\)\Z")
        self.assertIn('К оплате: 500 тг', issue[0])
        quick = [s for s in scripts if 'quick-issue-btn' in s]
        self.assertEqual(len(quick), 1)
        self.assertRegex(quick[0], r"confirm\('Быстрая выдача чека '[^\n]*\+ dueText\)\)")

    def test_rendered_js_compiles(self):
        """node --check по отрендеренным onclick и inline-скриптам (если есть node)."""
        import os
        import shutil
        import subprocess
        import tempfile
        import unittest
        node = shutil.which('node')
        if not node:
            raise unittest.SkipTest('node не установлен')
        onclicks, scripts = self._rendered_js()
        sources = [f'function _h() {{ {o} }}' for o in onclicks] + scripts
        for src in sources:
            with tempfile.NamedTemporaryFile('w', suffix='.js', delete=False, encoding='utf-8') as fh:
                fh.write(src)
            try:
                proc = subprocess.run([node, '--check', fh.name], capture_output=True, text=True,
                                      encoding='utf-8')
            finally:
                os.unlink(fh.name)
            self.assertEqual(proc.returncode, 0, proc.stderr + '\n' + src[:500])


class UpdateCellNumberTests(WarehouseBase):
    def setUp(self):
        self.client = Client()
        self.client.login(username='whw', password='p')

    def test_forbidden_for_client(self):
        c = Client()
        c.login(username='WHC', password='p')
        resp = c.post(reverse('update_cell_number'), data='{}', content_type='application/json')
        self.assertEqual(resp.status_code, 403)

    def test_bad_json(self):
        resp = self.client.post(reverse('update_cell_number'), data='not json',
                                content_type='application/json')
        self.assertEqual(resp.status_code, 400)

    def test_invalid_number_format(self):
        cell = StorageCell.objects.create(pickup_point=self.pp, cell_number='1', user=self.cli)
        resp = self.client.post(reverse('update_cell_number'),
                                data=json.dumps({'cell_id': cell.id, 'cell_number': 'abc'}),
                                content_type='application/json')
        self.assertEqual(resp.status_code, 400)

    def test_conflict(self):
        other = User.objects.create_user(username='WHC2', password='p')
        UserProfile.objects.create(user=other, phone='3', pickup=self.pp)
        c1 = StorageCell.objects.create(pickup_point=self.pp, cell_number='1', user=self.cli)
        StorageCell.objects.create(pickup_point=self.pp, cell_number='2', user=other)
        resp = self.client.post(reverse('update_cell_number'),
                                data=json.dumps({'cell_id': c1.id, 'cell_number': '2'}),
                                content_type='application/json')
        self.assertEqual(resp.status_code, 409)

    def test_success(self):
        cell = StorageCell.objects.create(pickup_point=self.pp, cell_number='1', user=self.cli)
        resp = self.client.post(reverse('update_cell_number'),
                                data=json.dumps({'cell_id': cell.id, 'cell_number': '5.1'}),
                                content_type='application/json')
        self.assertEqual(resp.status_code, 200)
        cell.refresh_from_db()
        self.assertEqual(cell.cell_number, '5.1')


class FindClientByReceiptTests(WarehouseBase):
    def setUp(self):
        self.client = Client()
        self.client.login(username='whw', password='p')

    def test_no_receipt(self):
        resp = self.client.get(reverse('warehouse_find_client_by_receipt'), {'receipt': ''})
        self.assertEqual(resp.status_code, 400)

    def test_unknown_receipt(self):
        resp = self.client.get(reverse('warehouse_find_client_by_receipt'), {'receipt': 'IC-999999'})
        self.assertEqual(resp.status_code, 404)

    def test_found(self):
        receipt = Receipt.objects.create(owner=self.cli, total_weight=1, total_price=1000)
        resp = self.client.get(reverse('warehouse_find_client_by_receipt'),
                               {'receipt': receipt.receipt_number})
        data = resp.json()
        self.assertTrue(data['found'])
        self.assertEqual(data['client_name'], 'WHC')
