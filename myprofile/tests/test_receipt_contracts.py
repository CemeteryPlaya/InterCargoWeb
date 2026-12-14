"""Тесты контрактов домена чеков/печати.

Запуск: python manage.py test myprofile.tests.test_receipt_contracts --settings=cargo.settings_test
"""
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from myprofile.models import Receipt, ReceiptItem, ReceiptItemPayment, TrackCode
from myprofile.receipt_lifecycle import detach_items, issue_to_client
from myprofile.receipt_money import record_payment
from register.models import PickupPoint, UserProfile
from myprofile.execution_validator import Severity, ExecutionContext, run_contracts
from myprofile.models import ContractViolation
from myprofile.execution_validator.receipt_contracts import (
    resolved_pickup_label,
    authoritative_pickup_label,
    one_pending_receipt_per_client_date_pickup,
    receipt_pickup_label_matches_authoritative,
    all_items_belong_to_receipt_owner,
    receipt_tracks_pickup_homogeneous,
    print_run_has_no_foreign_items,
    split_foreign_print_checks,
    validate_receipt_readonly,
    receipt_total_matches_items,
    receipt_paid_flag_matches_due,
)


class Base(TestCase):
    def setUp(self):
        self.pp_a = PickupPoint.objects.create(address="ул. А", premise_name="ПВЗ-А")
        self.pp_b = PickupPoint.objects.create(address="ул. Б", premise_name="ПВЗ-Б")
        self.user = User.objects.create_user(username="cli")
        UserProfile.objects.create(user=self.user, pickup=self.pp_a)
        self.label_a = str(self.pp_a)
        self.label_b = str(self.pp_b)

    def _track(self, code, pickup=None, owner=None, weight="1.0"):
        return TrackCode.objects.create(
            track_code=code, status="delivered", owner=owner or self.user,
            weight=Decimal(weight), delivery_pickup=pickup,
            delivered_date=timezone.localdate(),
        )

    def _receipt(self, owner=None, pickup_point=None, created_at=None):
        return Receipt.objects.create(
            owner=owner or self.user,
            pickup_point=pickup_point if pickup_point is not None else self.label_a,
            created_at=created_at or timezone.localdate(),
            total_weight=Decimal("1.0"),
        )

    def _ctx(self, receipt):
        return ExecutionContext(args=(), kwargs={}, result=receipt)


class ResolutionHelperTests(Base):
    def test_resolved_label_uses_delivery_pickup_override(self):
        t = self._track("T1", pickup=self.pp_b)
        self.assertEqual(resolved_pickup_label(t), self.label_b)

    def test_resolved_label_falls_back_to_profile(self):
        t = self._track("T2", pickup=None)
        self.assertEqual(resolved_pickup_label(t), self.label_a)

    def test_authoritative_label_homogeneous(self):
        r = self._receipt(pickup_point="")
        ReceiptItem.objects.create(receipt=r, track_code=self._track("T3", pickup=self.pp_b))
        ReceiptItem.objects.create(receipt=r, track_code=self._track("T4", pickup=self.pp_b))
        self.assertEqual(authoritative_pickup_label(r), self.label_b)

    def test_authoritative_label_disagreement_uses_profile(self):
        r = self._receipt(pickup_point="")
        ReceiptItem.objects.create(receipt=r, track_code=self._track("T5", pickup=self.pp_a))
        ReceiptItem.objects.create(receipt=r, track_code=self._track("T6", pickup=self.pp_b))
        self.assertEqual(authoritative_pickup_label(r), self.label_a)  # профиль = A


class ReceiptContractTests(Base):
    def _receipt_with_track(self, code, status="pending", pickup_point=None):
        r = self._receipt(pickup_point=pickup_point)
        Receipt.objects.filter(pk=r.pk).update(status=status)
        r.refresh_from_db()
        ReceiptItem.objects.create(receipt=r, track_code=self._track(code))
        return r

    def test_one_pending_receipt_per_key_passes_when_unique(self):
        r = self._receipt_with_track("U1")
        self.assertEqual(run_contracts([one_pending_receipt_per_client_date_pickup], self._ctx(r)), [])

    def test_one_pending_receipt_per_key_fails_on_pending_duplicate(self):
        self._receipt_with_track("U2")
        r2 = self._receipt_with_track("U3")  # тот же owner + дата + ПВЗ, оба pending
        violations = run_contracts([one_pending_receipt_per_client_date_pickup], self._ctx(r2))
        self.assertEqual(len(violations), 1)
        self.assertEqual(violations[0].severity, Severity.CRITICAL)

    def test_shipped_receipt_with_same_key_is_not_a_duplicate(self):
        self._receipt_with_track("U4", status="in_delivery")
        r2 = self._receipt_with_track("U5")
        self.assertEqual(run_contracts([one_pending_receipt_per_client_date_pickup], self._ctx(r2)), [])

    def test_other_pickup_same_date_is_not_a_duplicate(self):
        self._receipt_with_track("U6", pickup_point=self.label_b)
        r2 = self._receipt_with_track("U7")
        self.assertEqual(run_contracts([one_pending_receipt_per_client_date_pickup], self._ctx(r2)), [])

    def test_pickup_label_matches_authoritative_passes(self):
        r = self._receipt(pickup_point=self.label_b)
        ReceiptItem.objects.create(receipt=r, track_code=self._track("T7", pickup=self.pp_b))
        self.assertEqual(
            run_contracts([receipt_pickup_label_matches_authoritative], self._ctx(r)), []
        )

    def test_pickup_label_matches_authoritative_fails_on_wrong_label(self):
        r = self._receipt(pickup_point=self.label_a)  # метка A
        ReceiptItem.objects.create(receipt=r, track_code=self._track("T8", pickup=self.pp_b))  # но позиция → B
        violations = run_contracts([receipt_pickup_label_matches_authoritative], self._ctx(r))
        self.assertEqual(len(violations), 1)
        self.assertEqual(violations[0].severity, Severity.CRITICAL)

    def test_all_items_belong_to_owner_fails_on_foreign(self):
        other = User.objects.create_user(username="other")
        UserProfile.objects.create(user=other, pickup=self.pp_a)
        r = self._receipt()
        ReceiptItem.objects.create(receipt=r, track_code=self._track("T9", owner=other))
        violations = run_contracts([all_items_belong_to_receipt_owner], self._ctx(r))
        self.assertEqual(len(violations), 1)
        self.assertEqual(violations[0].severity, Severity.CRITICAL)

    def test_tracks_pickup_homogeneous_warns_on_disagreement(self):
        r = self._receipt(pickup_point="")
        ReceiptItem.objects.create(receipt=r, track_code=self._track("T10", pickup=self.pp_a))
        ReceiptItem.objects.create(receipt=r, track_code=self._track("T11", pickup=self.pp_b))
        violations = run_contracts([receipt_tracks_pickup_homogeneous], self._ctx(r))
        self.assertEqual(len(violations), 1)
        self.assertEqual(violations[0].severity, Severity.WARNING)

    def test_tracks_pickup_homogeneous_passes_when_single(self):
        r = self._receipt(pickup_point="")
        ReceiptItem.objects.create(receipt=r, track_code=self._track("T12", pickup=self.pp_a))
        self.assertEqual(
            run_contracts([receipt_tracks_pickup_homogeneous], self._ctx(r)), []
        )


class FrozenReceiptPickupContractTests(Base):
    """После pending чек заморожен: метка сверяется только с закреплёнными
    delivery_pickup треков; без закрепления ПВЗ неизвестен (решение 2.5)."""

    def _frozen(self, tracks, status="claimed", label=None):
        r = self._receipt(pickup_point=label if label is not None else self.label_a)
        for t in tracks:
            ReceiptItem.objects.create(receipt=r, track_code=t)
        Receipt.objects.filter(pk=r.pk).update(status=status)
        r.refresh_from_db()
        return r

    def _move_profile_to_b(self):
        UserProfile.objects.filter(user=self.user).update(pickup=self.pp_b)

    def test_pinned_frozen_receipt_ignores_profile_change(self):
        r = self._frozen([self._track("F1", pickup=self.pp_a)])
        self._move_profile_to_b()
        self.assertEqual(run_contracts([receipt_pickup_label_matches_authoritative,
                                        receipt_tracks_pickup_homogeneous], self._ctx(r)), [])

    def test_unpinned_frozen_receipt_is_unknown_not_violation(self):
        r = self._frozen([self._track("F2")])
        self._move_profile_to_b()
        self.assertEqual(run_contracts([receipt_pickup_label_matches_authoritative], self._ctx(r)), [])

    def test_frozen_receipt_with_wrong_pin_violates(self):
        r = self._frozen([self._track("F3", pickup=self.pp_b)], status="in_delivery")
        violations = run_contracts([receipt_pickup_label_matches_authoritative], self._ctx(r))
        self.assertEqual([v.severity for v in violations], [Severity.CRITICAL])

    def test_frozen_homogeneity_counts_only_pins(self):
        r = self._frozen([self._track("F4", pickup=self.pp_a), self._track("F5")])
        self._move_profile_to_b()                       # F5 теперь резолвится в B по профилю
        self.assertEqual(run_contracts([receipt_tracks_pickup_homogeneous], self._ctx(r)), [])

    def test_pending_receipt_with_stale_label_still_violates(self):
        r = self._receipt(pickup_point=self.label_a)
        ReceiptItem.objects.create(receipt=r, track_code=self._track("F6"))
        self._move_profile_to_b()                       # pending следует за профилем → метка устарела
        violations = run_contracts([receipt_pickup_label_matches_authoritative], self._ctx(r))
        self.assertEqual([v.severity for v in violations], [Severity.CRITICAL])


class Error2ReproTests(Base):
    """Ошибка #2 (чек #27481): клиент печатает выданный чек «Пушкина 8» после
    смены ПВЗ на «Акбулак 21» — контракт сверял с текущим профилем."""

    def test_print_old_receipt_after_pickup_change_has_no_violation(self):
        # Трек без закрепления delivery_pickup (старые посылки): только так прод-ошибка
        # и возникала — закреплённый трек сверялся бы с закреплением и до фикса.
        r = self._receipt(pickup_point=self.label_a)
        ReceiptItem.objects.create(receipt=r, track_code=self._track("E2"))
        Receipt.objects.filter(pk=r.pk).update(status="claimed")
        UserProfile.objects.filter(user=self.user).update(pickup=self.pp_b)

        self.client.force_login(self.user)
        resp = self.client.get(reverse("print_receipt", args=[r.pk]))

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(ContractViolation.objects.count(), 0)


class PrintRunContractTests(Base):
    def test_print_run_passes_when_all_in_selected(self):
        ctx = ExecutionContext(args=(), kwargs={}, extra={
            "selected_pickup_names": [self.label_a],
            "printed": [{"username": "cli", "pickup": self.label_a, "track": "T13"}],
        })
        self.assertEqual(run_contracts([print_run_has_no_foreign_items], ctx), [])

    def test_print_run_fails_on_foreign_pickup(self):
        ctx = ExecutionContext(args=(), kwargs={}, extra={
            "selected_pickup_names": [self.label_a],
            "printed": [{"username": "cli", "pickup": self.label_b, "track": "T14"}],
        })
        violations = run_contracts([print_run_has_no_foreign_items], ctx)
        self.assertEqual(len(violations), 1)
        self.assertEqual(violations[0].severity, Severity.CRITICAL)


class PrintWiringTests(Base):
    def test_split_separates_foreign_check_and_journals(self):
        checks = [
            {"username": "a", "address": self.label_a, "tracks": []},
            {"username": "b", "address": self.label_b, "tracks": []},  # чужой ПВЗ
        ]
        clean, excluded = split_foreign_print_checks([self.label_a], checks, function_name="t")
        self.assertEqual([c["username"] for c in clean], ["a"])
        self.assertEqual([c["username"] for c in excluded], ["b"])
        crit = ContractViolation.objects.filter(severity="critical")
        self.assertEqual(crit.count(), 1)
        self.assertEqual(crit.first().contract, "print_run_has_no_foreign_items")

    def test_split_keeps_all_when_clean(self):
        checks = [{"username": "a", "address": self.label_a, "tracks": []}]
        clean, excluded = split_foreign_print_checks([self.label_a], checks, function_name="t")
        self.assertEqual((clean, excluded), (checks, []))
        self.assertEqual(ContractViolation.objects.count(), 0)

    def test_validate_receipt_readonly_journals_violation(self):
        r = self._receipt(pickup_point=self.label_a)
        ReceiptItem.objects.create(receipt=r, track_code=self._track("PW1", pickup=self.pp_b))
        violations = validate_receipt_readonly(r, function_name="print_receipt")
        self.assertTrue(violations)
        self.assertTrue(ContractViolation.objects.filter(function="print_receipt").exists())


# ─────────────────────────────────────────────────────
# Контракты денег чека (spec §5.9)
# ─────────────────────────────────────────────────────

RATE = Decimal("2000")
RUNTIME_LOGGER = "myprofile.execution_validator.runtime"


class MoneyBase(Base):
    def _money_receipt(self, weights, status="accepted_pvz", source=Receipt.SOURCE_CARGO, code="M"):
        """Чек с позициями по тарифу RATE; total_price = Σ item_price."""
        r = Receipt.objects.create(owner=self.user, pickup_point=self.label_a, status=status,
                                   created_at=timezone.localdate(), source=source,
                                   price_per_kg=RATE)
        for n, w in enumerate(weights, 1):
            w = Decimal(w)
            ReceiptItem.objects.create(receipt=r, track_code=self._track(f"{code}{n}", weight=w),
                                       weight=w, item_rate=RATE, item_price=w * RATE)
        total = sum((Decimal(w) * RATE for w in weights), Decimal("0"))
        Receipt.objects.filter(pk=r.pk).update(total_price=total, total_weight=sum(map(Decimal, weights)))
        r.refresh_from_db()
        return r


class ReceiptTotalContractTests(MoneyBase):
    def test_consistent_total_passes(self):
        r = self._money_receipt(["1.0", "2.0"])
        self.assertEqual(run_contracts([receipt_total_matches_items], self._ctx(r)), [])

    def test_manual_total_update_is_a_violation(self):
        r = self._money_receipt(["1.0", "2.0"])
        Receipt.objects.filter(pk=r.pk).update(total_price=Decimal("5000"))
        violations = run_contracts([receipt_total_matches_items], self._ctx(r))
        self.assertEqual(len(violations), 1)
        v = violations[0]
        self.assertEqual(v.severity, Severity.WARNING)
        self.assertEqual(v.context["receipts"], [{
            "receipt_id": r.pk, "receipt_number": r.receipt_number,
            "total_price": "5000", "items_sum": "6000",
        }])

    def test_dibuyer_receipt_is_exempt(self):
        r = self._money_receipt(["1.0"], source=Receipt.SOURCE_DIBUYER)
        Receipt.objects.filter(pk=r.pk).update(total_price=Decimal("777"))
        self.assertEqual(run_contracts([receipt_total_matches_items], self._ctx(r)), [])


class ReceiptPaidFlagContractTests(MoneyBase):
    def test_paid_flag_without_payments_is_a_violation(self):
        r = self._money_receipt(["1.0"])
        Receipt.objects.filter(pk=r.pk).update(is_paid=True)
        violations = run_contracts([receipt_paid_flag_matches_due], self._ctx(r))
        self.assertEqual(len(violations), 1)
        self.assertEqual(violations[0].context["receipts"], [{
            "receipt_id": r.pk, "receipt_number": r.receipt_number,
            "is_paid": True, "amount_due": "2000",
        }])

    def test_unpaid_flag_with_nothing_due_is_a_violation(self):
        r = self._money_receipt(["1.0"])
        record_payment([(r.items.get(), Decimal("2000"))], method=ReceiptItemPayment.METHOD_CARD)
        Receipt.objects.filter(pk=r.pk).update(is_paid=False)
        self.assertEqual(len(run_contracts([receipt_paid_flag_matches_due], self._ctx(r))), 1)

    def test_consistent_flags_pass(self):
        unpaid = self._money_receipt(["1.0"], code="U")
        paid = self._money_receipt(["1.0"], code="P")
        record_payment([(paid.items.get(), Decimal("2000"))], method=ReceiptItemPayment.METHOD_CARD)
        for r in (unpaid, paid):
            self.assertEqual(run_contracts([receipt_paid_flag_matches_due], self._ctx(r)), [])

    def test_zero_total_and_dibuyer_receipts_are_exempt(self):
        free = self._money_receipt(["0"], code="F")
        partner = self._money_receipt(["1.0"], source=Receipt.SOURCE_DIBUYER, code="D")
        for r in (free, partner):
            Receipt.objects.filter(pk=r.pk).update(is_paid=True)
            self.assertEqual(run_contracts([receipt_paid_flag_matches_due], self._ctx(r)), [])


class MoneyContractWiringTests(MoneyBase):
    """record_payment / issue_to_client / detach_items журналируют нарушения,
    но не откатываются (WARNING)."""

    def _violations(self, contract_name, function_suffix):
        return ContractViolation.objects.filter(contract=contract_name,
                                                function__endswith=function_suffix)

    def test_record_payment_journals_total_drift_and_still_records(self):
        r = self._money_receipt(["1.0", "2.0"])
        Receipt.objects.filter(pk=r.pk).update(total_price=Decimal("5000"))
        with self.assertLogs(RUNTIME_LOGGER, level="WARNING"):
            created = record_payment([(r.items.first(), Decimal("2000"))],
                                     method=ReceiptItemPayment.METHOD_CARD)
        self.assertEqual(len(created), 1)
        self.assertTrue(self._violations("receipt_total_matches_items", ".record_payment").exists())
        self.assertFalse(self._violations("receipt_paid_flag_matches_due", ".record_payment").exists())

    def test_clean_record_payment_journals_nothing(self):
        r = self._money_receipt(["1.0"])
        record_payment([(r.items.get(), Decimal("2000"))], method=ReceiptItemPayment.METHOD_CARD)
        self.assertFalse(ContractViolation.objects.exists())

    def test_issue_to_client_journals_total_drift_and_still_issues(self):
        r = self._money_receipt(["1.0"])
        Receipt.objects.filter(pk=r.pk).update(total_price=Decimal("1"))
        with self.assertLogs(RUNTIME_LOGGER, level="WARNING"):
            issue_to_client(Receipt.objects.filter(pk=r.pk), self.user)
        r.refresh_from_db()
        self.assertEqual(r.status, "claimed")
        self.assertTrue(r.is_paid)
        self.assertTrue(self._violations("receipt_total_matches_items", ".issue_to_client").exists())

    def test_clean_issue_to_client_journals_nothing(self):
        r = self._money_receipt(["1.0", "0.5"])
        issue_to_client([r], self.user)
        self.assertFalse(ContractViolation.objects.exists())

    def test_detach_items_checks_source_receipt_too(self):
        """Исходный чек (позиция из него ушла) не виден в результате detach_items —
        контракт берёт его из аргументов до вызова."""
        from unittest import mock
        r = self._money_receipt(["1.0", "2.0"], status="delivered_pvz")
        item = r.items.order_by("id").last()
        with (
            mock.patch("myprofile.signals._recalc_receipt_safe"),  # итоги не пересчитаны
            self.assertLogs(RUNTIME_LOGGER, level="WARNING"),
        ):
            moved = detach_items([item], reason="Посылки нет", actor=self.user)
        target = moved[item.pk]
        self.assertNotEqual(target.pk, r.pk)
        bad = self._violations("receipt_total_matches_items", ".detach_items").get()
        self.assertEqual({b["receipt_id"] for b in bad.context["receipts"]}, {r.pk, target.pk})

    def test_clean_detach_items_journals_nothing(self):
        r = self._money_receipt(["1.0", "2.0"], status="delivered_pvz")
        detach_items([r.items.order_by("id").last()], reason="Посылки нет", actor=self.user)
        self.assertFalse(ContractViolation.objects.exists())
