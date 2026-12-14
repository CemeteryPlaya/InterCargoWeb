"""Перенос данных клиента между аккаунтами (Сервис → Перенос данных), поиск
владельца без учёта регистра при приходе и привязка трек-кода к клиенту,
который его ввёл (myprofile/client_transfer.py).

Запуск: python manage.py test myprofile.tests.test_client_transfer --settings=cargo.settings_test
"""
import datetime
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from dibuyer.models import BuyerOrder, DibuyerChat, DibuyerMessage
from myprofile.client_transfer import (
    TransferError, duplicate_login_groups, find_user_by_login, transfer_client_data,
)
from myprofile.models import (
    Arrival, ArrivalSession, ArrivalSessionItem, DeliveryHistory, ExtraditionPackage,
    GlobalSettings, Receipt, ReceiptItem, ReceiptQrCode, StorageCell, TrackCode,
)
from myprofile.views.utils import find_owner_by_login, resolve_owner
from register.models import PickupPoint, UserProfile

D = datetime.date(2026, 10, 1)


class Base(TestCase):
    def setUp(self):
        self.pp = PickupPoint.objects.create(address="Пушкина 8", premise_name="Ozon")
        self.pp_b = PickupPoint.objects.create(address="Акбулак 21", premise_name="Ozon")
        # Основной аккаунт клиента и двойник, созданный приходом («ivan» вместо «IVAN»)
        self.main = User.objects.create_user(username="IVAN", password="p")
        UserProfile.objects.create(user=self.main, pickup=self.pp, phone="1")
        self.twin = User.objects.create_user(username="ivan", is_active=False)
        UserProfile.objects.create(user=self.twin, phone="", is_registered=False)
        self.staff = User.objects.create_user(username="op", password="p")
        UserProfile.objects.create(user=self.staff, is_staff=True, phone="9")
        self.driver = User.objects.create_user(username="drv")
        UserProfile.objects.create(user=self.driver, phone="8")

    def _track(self, code, owner, status="delivered", date=D):
        return TrackCode.objects.create(track_code=code, status=status, owner=owner,
                                        weight=Decimal("1.000"), delivered_date=date)

    def _receipt(self, owner, tracks, status="pending", date=D, pickup=None):
        pickup = pickup or self.pp
        r = Receipt.objects.create(owner=owner, created_at=date, status=status, pickup=pickup,
                                   pickup_point=str(pickup), price_per_kg=Decimal("1000"))
        for t in tracks:
            ReceiptItem.objects.create(receipt=r, track_code=t, item_rate=Decimal("1000"),
                                       item_price=Decimal("1000"))
        r.total_weight = Decimal(len(tracks))
        r.total_price = Decimal(1000 * len(tracks))
        r._allow_content_update = True
        r.save()
        return r


class TransferServiceTests(Base):
    def test_delivered_receipt_moves_in_place_with_delivery(self):
        """Корень бага: пересозданный чек терял доставку и снова попадал в «Доставку»."""
        track = self._track("T1", self.twin, status="ready")
        delivery = DeliveryHistory.objects.create(
            driver=self.driver, pickup_point=self.pp, taken_at=timezone.now(),
            delivered_at=timezone.now())
        delivery.track_codes.add(track)
        receipt = self._receipt(self.twin, [track], status="delivered_pvz")
        receipt.delivery = delivery
        receipt.save(update_fields=["delivery"])
        number = receipt.receipt_number

        summary = transfer_client_data(self.twin, self.main, changed_by=self.staff)

        receipt.refresh_from_db()
        track.refresh_from_db()
        self.assertEqual(summary.tracks, 1)
        self.assertEqual(summary.receipts, 1)
        self.assertEqual(track.owner, self.main)
        self.assertEqual(receipt.owner, self.main)
        self.assertEqual(receipt.receipt_number, number)
        self.assertEqual(receipt.status, "delivered_pvz")
        self.assertEqual(receipt.delivery_id, delivery.pk)
        self.assertEqual(ReceiptItem.objects.get(track_code=track).receipt_id, receipt.pk)
        self.assertEqual(Receipt.objects.count(), 1)
        self.assertEqual(ReceiptQrCode.objects.get(receipt=receipt).owner, self.main)

    def test_pending_duplicates_are_merged(self):
        own = self._receipt(self.main, [self._track("M1", self.main)])
        self._receipt(self.twin, [self._track("T1", self.twin)])

        summary = transfer_client_data(self.twin, self.main)

        self.assertEqual(summary.merged_pending, 1)
        pending = Receipt.objects.filter(owner=self.main, status="pending")
        self.assertEqual(pending.count(), 1)
        self.assertEqual(pending.get().pk, own.pk)
        self.assertEqual(own.items.count(), 2)

    def test_pending_receipt_follows_target_pickup(self):
        self.main.userprofile.pickup = self.pp_b
        self.main.userprofile.save()
        r = self._receipt(self.twin, [self._track("T1", self.twin)], pickup=self.pp)

        transfer_client_data(self.twin, self.main)

        r.refresh_from_db()
        self.assertEqual(r.pickup_id, self.pp_b.pk)

    def test_arrival_logins_replaced(self):
        """Иначе «Актуализировать приход» вернул бы треки двойнику."""
        track = self._track("T1", self.twin)
        arrival = Arrival.objects.create(date=D, raw_data={
            "track_codes": ["T1", "OTHER"], "usernames": ["ivan", "PETR"], "weights": ["1", "2"]})
        arrival.track_codes.add(track)
        session = ArrivalSession.objects.create(date=D)
        ArrivalSessionItem.objects.create(session=session, track_code="T1", owner_name="ivan",
                                          row_number=0)

        transfer_client_data(self.twin, self.main)

        arrival.refresh_from_db()
        self.assertEqual(arrival.raw_data["usernames"], ["IVAN", "PETR"])
        self.assertEqual(ArrivalSessionItem.objects.get(track_code="T1").owner_name, "IVAN")

    def test_packages_cells_orders_and_chat(self):
        track = self._track("T1", self.twin, status="ready")
        receipt = self._receipt(self.twin, [track], status="accepted_pvz")
        package = ExtraditionPackage.objects.create(user=self.twin)
        package.receipts.add(receipt)
        StorageCell.objects.create(pickup_point=self.pp, cell_number="5", user=self.twin)
        order = BuyerOrder.objects.create(client=self.twin)
        src_chat = DibuyerChat.objects.create(client=self.twin)
        DibuyerMessage.objects.create(chat=src_chat, sender=self.twin,
                                      author_role=DibuyerMessage.ROLE_CLIENT, text="hi")
        dst_chat = DibuyerChat.objects.create(client=self.main)

        summary = transfer_client_data(self.twin, self.main)

        self.assertEqual(ExtraditionPackage.objects.get(pk=package.pk).user, self.main)
        self.assertEqual(StorageCell.objects.get(cell_number="5").user, self.main)
        self.assertEqual(BuyerOrder.objects.get(pk=order.pk).client, self.main)
        self.assertFalse(DibuyerChat.objects.filter(pk=src_chat.pk).exists())
        msg = DibuyerMessage.objects.get()
        self.assertEqual((msg.chat_id, msg.sender_id), (dst_chat.pk, self.main.pk))
        self.assertEqual(summary.storage_cells, 1)

    def test_cell_conflict_reported_not_moved(self):
        StorageCell.objects.create(pickup_point=self.pp, cell_number="5", user=self.twin)
        StorageCell.objects.create(pickup_point=self.pp, cell_number="7", user=self.main)

        summary = transfer_client_data(self.twin, self.main)

        self.assertEqual(StorageCell.objects.get(cell_number="5").user, self.twin)
        self.assertEqual(summary.cell_conflicts[0]["source_cell"], "5")
        self.assertEqual(summary.cell_conflicts[0]["target_cell"], "7")

    def test_deactivate_source(self):
        other = User.objects.create_user(username="IVAN2")
        UserProfile.objects.create(user=other, phone="3")
        summary = transfer_client_data(other, self.main, deactivate_source=True)
        other.refresh_from_db()
        self.assertTrue(summary.source_deactivated)
        self.assertFalse(other.is_active)

    def test_refuses_same_and_staff(self):
        with self.assertRaises(TransferError):
            transfer_client_data(self.main, self.main)
        with self.assertRaises(TransferError):
            transfer_client_data(self.staff, self.main)
        with self.assertRaises(TransferError):
            transfer_client_data(self.twin, self.staff)

    def test_lookup_helpers(self):
        self.assertEqual(find_user_by_login("ivan"), self.twin)
        self.assertEqual(find_user_by_login("IVAN"), self.main)
        self.assertIsNone(find_user_by_login("Ivan"))  # два кандидата — нужен точный логин
        groups = duplicate_login_groups()
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["target"], self.main)
        self.assertEqual(groups[0]["sources"], [self.twin])


class TransferViewTests(Base):
    def setUp(self):
        super().setUp()
        self.client.login(username="op", password="p")

    def test_client_forbidden(self):
        self.client.login(username="IVAN", password="p")
        self.assertEqual(self.client.get(reverse("service_client_transfer")).status_code, 403)

    def _sections(self, resp, side):
        return {s["key"]: s["rows"] for s in resp.context[f"{side}_sections"]}

    def test_preview(self):
        self._track("T1", self.twin)
        resp = self.client.get(reverse("service_client_transfer"), {"source": "ivan", "target": "IVAN"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._sections(resp, "source")["tracks"][0]["cells"][0], "T1")
        self.assertEqual(resp.context["source_total"], 1)
        self.assertTrue(resp.context["source_is_twin"])
        self.assertNotIn("result", resp.context)

    def test_result_marks_rows_successful(self):
        """После переноса левый столбец пуст, в правом у перенесённых записей — «Успешно»."""
        own = self._receipt(self.main, [self._track("M1", self.main)])
        twin_track = self._track("T1", self.twin)
        merged = self._receipt(self.twin, [twin_track])
        frozen_track = self._track("T2", self.twin, status="ready")
        frozen = self._receipt(self.twin, [frozen_track], status="delivered_pvz")
        self.client.post(reverse("service_client_transfer_run"),
                         {"source": "ivan", "target": "IVAN", "confirm": "1"})

        resp = self.client.get(reverse("service_client_transfer"), {"source": "ivan", "target": "IVAN"})
        self.assertTrue(resp.context["source_empty"])
        target = self._sections(resp, "target")
        status = {r["id"]: r.get("ok") for r in target["tracks"]}
        self.assertEqual(status, {twin_track.pk: True, frozen_track.pk: True,
                                  TrackCode.objects.get(track_code="M1").pk: None})
        receipts = {r["id"]: r.get("ok") for r in target["receipts"]}
        self.assertEqual(receipts, {own.pk: None, frozen.pk: True})
        result = resp.context["result"]
        self.assertEqual(result["merged"], [{"number": merged.receipt_number,
                                             "into": own.receipt_number, "ok": True}])
        self.assertEqual((result["ok_count"], result["fail_count"]), (4, 0))
        self.assertContains(resp, "Успешно")

    def test_result_marks_cell_conflict_as_failed(self):
        StorageCell.objects.create(pickup_point=self.pp, cell_number="5", user=self.twin)
        StorageCell.objects.create(pickup_point=self.pp, cell_number="7", user=self.main)
        self.client.post(reverse("service_client_transfer_run"),
                         {"source": "ivan", "target": "IVAN", "confirm": "1"})
        resp = self.client.get(reverse("service_client_transfer"), {"source": "ivan", "target": "IVAN"})
        left = self._sections(resp, "source")["storage_cells"]
        self.assertEqual([r.get("ok") for r in left], [False])
        self.assertEqual(resp.context["result"]["fail_count"], 1)
        self.assertContains(resp, "Не успешно")

    def test_run_requires_confirmation(self):
        track = self._track("T1", self.twin)
        self.client.post(reverse("service_client_transfer_run"), {"source": "ivan", "target": "IVAN"})
        track.refresh_from_db()
        self.assertEqual(track.owner, self.twin)

    def test_run(self):
        track = self._track("T1", self.twin)
        resp = self.client.post(reverse("service_client_transfer_run"),
                                {"source": "ivan", "target": "IVAN", "confirm": "1"})
        self.assertEqual(resp.status_code, 302)
        track.refresh_from_db()
        self.assertEqual(track.owner, self.main)


class ResolveOwnerCaseTests(Base):
    def test_resolve_prefers_active_case_insensitive(self):
        self.assertEqual(resolve_owner("ivan")[0], self.main)
        self.assertEqual(find_owner_by_login("Ivan"), self.main)

    def test_resolve_creates_uppercase_ghost(self):
        user, _ = resolve_owner("petr")
        self.assertEqual(user.username, "PETR")
        self.assertFalse(user.is_active)
        self.assertEqual(resolve_owner("Petr")[0], user)


class GoodsArrivalCaseTests(Base):
    """Приход с логином не в том регистре не плодит двойников и не вынимает позиции
    двойника из доставленного чека."""

    def setUp(self):
        super().setUp()
        GlobalSettings.objects.create(price_per_kg=Decimal("1000"))
        self.client.login(username="op", password="p")

    def _complete(self, code, owner_name):
        session = ArrivalSession.objects.create(date=timezone.localdate(), created_by=self.staff)
        ArrivalSessionItem.objects.create(session=session, track_code=code, owner_name=owner_name,
                                          weight=Decimal("1.0"), row_number=0)
        self.client.post(reverse("goods_arrival_complete", args=[session.id]))

    def test_lowercase_login_goes_to_registered_client(self):
        self.twin.delete()
        self._complete("NEW1", "ivan")
        self.assertEqual(TrackCode.objects.get(track_code="NEW1").owner, self.main)
        self.assertFalse(User.objects.filter(username="ivan").exists())

    def test_client_added_track_not_moved_to_twin(self):
        track = TrackCode.objects.create(track_code="CL1", status="user_added", owner=self.main)
        self._complete("CL1", "ivan")
        track.refresh_from_db()
        self.assertEqual(track.owner, self.main)

    def test_twin_track_in_delivered_receipt_keeps_receipt(self):
        track = self._track("TW1", self.twin, status="ready")
        receipt = self._receipt(self.twin, [track], status="delivered_pvz")
        self._complete("TW1", "IVAN")
        track.refresh_from_db()
        self.assertEqual(track.owner, self.twin)
        self.assertEqual(ReceiptItem.objects.get(track_code=track).receipt_id, receipt.pk)
        self.assertEqual(Receipt.objects.count(), 1)


class ClientAddTrackTests(Base):
    def setUp(self):
        super().setUp()
        self.client.login(username="IVAN", password="p")

    def _add(self, code):
        return self.client.post(reverse("track_codes"), {"track_code": code, "description": ""})

    def test_track_of_case_twin_not_claimed(self):
        """Перенос данных двойника — только вручную через «Сервис»."""
        track = self._track("T1", self.twin)
        receipt = self._receipt(self.twin, [track], status="delivered_pvz")
        self._add("T1")
        track.refresh_from_db()
        receipt.refresh_from_db()
        self.assertEqual(track.owner, self.twin)
        self.assertEqual(receipt.owner, self.twin)

    def test_track_of_other_client_not_claimed(self):
        petr = User.objects.create_user(username="PETR")
        UserProfile.objects.create(user=petr, phone="4")
        track = self._track("T1", petr)
        self._add("T1")
        track.refresh_from_db()
        self.assertEqual(track.owner, petr)

    def test_track_code_matched_case_insensitive(self):
        track = TrackCode.objects.create(track_code="YT123", status="shipped_cn")
        self._add("yt123")
        track.refresh_from_db()
        self.assertEqual(track.owner, self.main)
        self.assertEqual(TrackCode.all_objects.filter(track_code__iexact="yt123").count(), 1)


class AutoCustomsDaysSettingTests(TestCase):
    def test_default_is_six(self):
        from myprofile.track_lifecycle import get_auto_customs_days
        self.assertEqual(get_auto_customs_days(), 6)

    def test_setting_from_admin_is_used(self):
        from myprofile.track_lifecycle import auto_advance_shipped_to_customs, get_auto_customs_days
        GlobalSettings.objects.create(price_per_kg=Decimal("1000"), auto_customs_days=3)
        self.assertEqual(get_auto_customs_days(), 3)
        today = timezone.localdate()
        due = TrackCode.objects.create(track_code="S1", status="shipped_cn",
                                       date_shipped_cn=today - datetime.timedelta(days=3))
        early = TrackCode.objects.create(track_code="S2", status="shipped_cn",
                                         date_shipped_cn=today - datetime.timedelta(days=2))
        auto_advance_shipped_to_customs()
        due.refresh_from_db()
        early.refresh_from_db()
        self.assertEqual(due.status, "at_customs")
        self.assertEqual(early.status, "shipped_cn")

class TransferPagePresentationTests(Base):
    def test_empty_page_has_no_placeholder_row(self):
        """Пока логины не выбраны, строки «Укажите логин» нет — только поля логинов."""
        self.client.login(username="op", password="p")
        resp = self.client.get(reverse("service_client_transfer"))
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, "Укажите логин")
        self.assertContains(resp, 'md:min-w-[720px]')
