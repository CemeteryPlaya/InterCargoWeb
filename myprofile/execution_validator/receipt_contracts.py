"""Контракты домена чеков и печати.

Базовое понятие — resolved_pickup(track): ПВЗ, в который реально едет позиция.
    = track.delivery_pickup (если задан override), иначе ПВЗ из профиля владельца.

Единый ПВЗ чека (authoritative) вычисляется детерминированно:
    - если все позиции резолвятся в один ПВЗ → он;
    - если расходятся (аномалия) → ПВЗ из профиля владельца чека.
Эту же функцию использует и фикс create_receipts_for_user, и контракт проверки
метки — чтобы правило было единым источником истины.

Это правило действует для pending-чека (он следует за ПВЗ). После pending чек
заморожен: его факт — только закреплённые delivery_pickup треков; трек без
закрепления не говорит о ПВЗ ничего (unknown), текущий профиль не учитывается.
"""
from django.db.models import Q

from .contracts import ExecutionContext, Severity, contract, require, run_contracts


# ─────────────────────────────────────────────────────
# Хелперы резолвинга ПВЗ
# ─────────────────────────────────────────────────────

def _profile_pickup_obj(user):
    if user is None:
        return None
    profile = getattr(user, "userprofile", None)
    if profile and profile.pickup_id:
        return profile.pickup
    return None


def resolved_pickup_obj(track):
    """PickupPoint, в который реально едет трек (override → иначе профиль)."""
    if track is None:
        return None
    if track.delivery_pickup_id and track.delivery_pickup:
        return track.delivery_pickup
    return _profile_pickup_obj(track.owner)


def resolved_pickup_label(track):
    """Строковая метка resolved-ПВЗ трека ('' если не определён)."""
    obj = resolved_pickup_obj(track)
    return str(obj) if obj else ""


def _item_pickup_objs(receipt):
    """{pickup_id: PickupPoint} по позициям чека (только с трек-кодом)."""
    objs = {}
    items = receipt.items.select_related(
        "track_code__delivery_pickup", "track_code__owner__userprofile__pickup")
    for item in items:
        if item.track_code_id and item.track_code:
            obj = resolved_pickup_obj(item.track_code)
            if obj:
                objs[obj.id] = obj
    return objs


def _item_pickup_labels(receipt):
    """Множество непустых resolved-меток ПВЗ по позициям чека."""
    return {str(o) for o in _item_pickup_objs(receipt).values()}


def authoritative_pickup_obj(receipt):
    """Единый PickupPoint чека по детерминированному правилу (см. docstring)."""
    objs = _item_pickup_objs(receipt)
    if len(objs) == 1:
        return next(iter(objs.values()))
    # 0 или >1 (аномалия/нет данных) → ПВЗ из профиля владельца
    return _profile_pickup_obj(receipt.owner)


def authoritative_pickup_label(receipt):
    """Метка единого ПВЗ чека ('' → текущая метка как запасной вариант)."""
    obj = authoritative_pickup_obj(receipt)
    if obj:
        return str(obj)
    return receipt.pickup_point or ""


def _pinned_pickup_objs(receipt):
    """{pickup_id: PickupPoint} закреплённых ПВЗ (track.delivery_pickup) позиций чека."""
    return {
        item.track_code.delivery_pickup_id: item.track_code.delivery_pickup
        for item in receipt.items.select_related("track_code__delivery_pickup")
        if item.track_code_id and item.track_code.delivery_pickup_id
    }


def _pinned_pickup_labels(receipt):
    """Метки закреплённых ПВЗ (track.delivery_pickup) позиций чека."""
    return {str(o) for o in _pinned_pickup_objs(receipt).values()}


def _fact_pickup_labels(receipt):
    """Фактические ПВЗ позиций: pending — resolved (override → профиль),
    после pending — только закреплённые (замороженный чек не следует за профилем)."""
    if receipt.status == "pending":
        return _item_pickup_labels(receipt)
    return _pinned_pickup_labels(receipt)


# ─────────────────────────────────────────────────────
# Контракты уровня чека
# ─────────────────────────────────────────────────────

@contract(severity=Severity.CRITICAL)
def one_pending_receipt_per_client_date_pickup(ctx):
    """На (клиент, дата, ПВЗ, источник) не больше одного pending-чека с позициями-треками.

    Источник — Inter Cargo или партнёрский Di.Buyer: у клиента законно бывают оба
    pending-чека на одну дату и ПВЗ (myprofile/partner_receipts.py).

    Чеки после pending заморожены и ключ не занимают: у клиента может быть
    уехавший чек и новый pending-чек на ту же дату и ПВЗ (решение D4).
    """
    from myprofile.models import Receipt

    r = ctx.result
    if r is None or r.owner_id is None or r.status != "pending":
        return
    if not r.items.filter(track_code__isnull=False).exists():
        return
    from myprofile.receipt_pickup import pickup_q

    same_pickup = pickup_q(r.pickup) if r.pickup_id else Q(pickup__isnull=True, pickup_point=r.pickup_point or "")
    dupes = list(
        Receipt.objects
        .filter(same_pickup, owner_id=r.owner_id, created_at=r.created_at, status="pending",
                source=r.source, items__track_code__isnull=False)
        .exclude(pk=r.pk)
        .distinct()
        .values_list("pk", flat=True)
    )
    require(
        not dupes,
        f"У клиента #{r.owner_id} уже есть pending-чек на {r.created_at} "
        f"для ПВЗ '{r.pickup_point or ''}': {dupes}",
        receipt_id=r.pk, owner_id=r.owner_id, date=str(r.created_at),
        pickup=r.pickup_point or "", duplicates=dupes,
    )


@contract(severity=Severity.CRITICAL)
def receipt_pickup_label_matches_authoritative(ctx):
    """Метка и ссылка ПВЗ чека совпадают с фактическим ПВЗ.

    pending — с вычисленным единым ПВЗ (override → профиль), чек перевешивается:
    метка = его текущее название, ссылка (если задана) = он сам.
    После pending — только с закреплённым delivery_pickup треков; при наличии
    ссылки сверяется ссылка (переименование ПВЗ не нарушение), иначе метка. Нет
    закрепления (или закрепления расходятся — это ловит
    receipt_tracks_pickup_homogeneous) — ПВЗ неизвестен, сверять не с чем.
    """
    r = ctx.result
    if r is None:
        return
    actual = r.pickup_point or ""
    if r.status == "pending":
        obj = authoritative_pickup_obj(r)
        expected = str(obj) if obj else actual
        link_ok = obj is None or r.pickup_id in (None, obj.id)
    else:
        pinned = _pinned_pickup_objs(r)
        if len(pinned) != 1:
            return
        obj = next(iter(pinned.values()))
        expected = str(obj)
        if r.pickup_id:
            # Есть ссылка — сверяем её; устаревшее название в метке не нарушение
            link_ok = r.pickup_id == obj.id
            actual = expected
        else:
            link_ok = True
    require(
        actual == expected and link_ok,
        f"Чек #{r.pk}: метка ПВЗ '{r.pickup_point or ''}' (ссылка #{r.pickup_id}) ≠ "
        f"фактическому '{expected}' (#{obj.id if obj else None})",
        receipt_id=r.pk, label=r.pickup_point or "", expected=expected,
        pickup_id=r.pickup_id, expected_pickup_id=obj.id if obj else None,
    )


@contract(severity=Severity.CRITICAL)
def all_items_belong_to_receipt_owner(ctx):
    """Все позиции чека принадлежат владельцу чека."""
    r = ctx.result
    if r is None or r.owner_id is None:
        return
    foreign = []
    for item in r.items.select_related("track_code").all():
        if item.track_code_id and item.track_code and item.track_code.owner_id != r.owner_id:
            foreign.append(item.track_code.track_code)
    require(
        not foreign,
        f"Чек #{r.pk}: позиции чужого владельца: {foreign}",
        receipt_id=r.pk, owner_id=r.owner_id, foreign=foreign,
    )


@contract(severity=Severity.WARNING)
def receipt_tracks_pickup_homogeneous(ctx):
    """Все позиции чека ведут в один ПВЗ (иначе аномалия — берём профиль).
    Для замороженного чека учитываются только закреплённые ПВЗ треков."""
    r = ctx.result
    if r is None:
        return
    labels = _fact_pickup_labels(r)
    require(
        len(labels) <= 1,
        f"Чек #{r.pk}: позиции ведут на разные ПВЗ: {sorted(labels)}",
        receipt_id=r.pk, pickups=sorted(labels),
    )


# ─────────────────────────────────────────────────────
# Контракт уровня клиента (sync_pending_receipts_for_user)
# ─────────────────────────────────────────────────────

@contract(severity=Severity.CRITICAL)
def owner_pending_receipts_follow_pickup_rule(ctx):
    """Pending-чеки клиента (первый аргумент — user) однородны по ПВЗ, их метка
    совпадает с authoritative, и на (дата, ПВЗ, источник) не больше одного pending-чека
    с позициями-треками (чек только с архивными позициями ключ не занимает).
    Посылки партнёра Di.Buyer — только в чеке Di.Buyer, остальные — только в чеке
    Inter Cargo. Чеки в других статусах заморожены и здесь не проверяются."""
    from myprofile.models import Receipt, ReceiptItem
    from myprofile.partner_receipts import SOURCE_DIBUYER, partner_track_ids

    user = ctx.args[0] if ctx.args else ctx.kwargs.get("user")
    if user is None:
        return
    problems = []
    seen_keys = {}
    pending = list(Receipt.objects.filter(owner=user, status="pending").order_by("id"))
    partner_ids = partner_track_ids(
        ReceiptItem.objects.filter(receipt__in=pending).values_list("track_code_id", flat=True))
    for r in pending:
        track_ids = set(r.items.filter(track_code__isnull=False).values_list("track_code_id", flat=True))
        foreign = (track_ids - partner_ids) if r.source == SOURCE_DIBUYER else (track_ids & partner_ids)
        if foreign:
            problems.append({"receipt_id": r.pk, "problem": "mixed_source",
                             "source": r.source, "foreign_tracks": sorted(foreign)})
        labels = sorted(_item_pickup_labels(r))
        if len(labels) > 1:
            problems.append({"receipt_id": r.pk, "problem": "mixed", "pickups": labels})
        expected = authoritative_pickup_label(r)
        obj = authoritative_pickup_obj(r)
        if (r.pickup_point or "") != expected or (obj is not None and r.pickup_id != obj.id):
            problems.append({"receipt_id": r.pk, "problem": "label",
                             "label": r.pickup_point or "", "expected": expected,
                             "pickup_id": r.pickup_id, "expected_pickup_id": obj.id if obj else None})
        if not labels:
            continue
        key = (r.created_at, ("pickup", r.pickup_id) if r.pickup_id else ("label", r.pickup_point or ""),
               r.source)
        if key in seen_keys:
            problems.append({"receipt_id": r.pk, "problem": "duplicate", "same_as": seen_keys[key]})
        seen_keys.setdefault(key, r.pk)
    require(
        not problems,
        f"Клиент #{user.pk}: pending-чеки нарушают правило ПВЗ: {problems}",
        owner_id=user.pk, problems=problems,
    )


# ─────────────────────────────────────────────────────
# Контракты денег чека (spec §5.9): сумма = Σ позиций, is_paid ⇔ к оплате 0
# ─────────────────────────────────────────────────────
#
# Уровень WARNING: нарушение журналируется (ContractViolation), но операция не
# откатывается. Под эти контракты попадают запись оплаты картой (колбэк банка) и
# выдача на ПВЗ — откатить их из-за расхождения, оставшегося в чеке со старых
# данных, хуже, чем зафиксировать его для разбора (audit_receipt_amounts).

TOUCHED_RECEIPTS_KEY = "touched_receipt_ids"


def _receipt_ids_of(objects):
    """pk чеков, на которые ссылаются объекты: чек, позиция, оплата позиции,
    пара (позиция, сумма). Позиции/оплаты — по текущему чеку позиции в БД."""
    from myprofile.models import Receipt, ReceiptItem, ReceiptItemPayment

    receipt_ids, item_ids = set(), set()
    for obj in objects:
        if isinstance(obj, tuple) and obj:
            obj = obj[0]
        if isinstance(obj, Receipt):
            receipt_ids.add(obj.pk)
        elif isinstance(obj, ReceiptItem):
            item_ids.add(obj.pk)
        elif isinstance(obj, ReceiptItemPayment):
            item_ids.add(obj.item_id)
    if item_ids:
        receipt_ids.update(ReceiptItem.objects.filter(pk__in=item_ids)
                           .values_list("receipt_id", flat=True))
    receipt_ids.discard(None)
    return receipt_ids


@contract(severity=Severity.WARNING)
def remember_touched_receipts(ctx):
    """Pre-шаг (не проверка, не нарушается): запоминает чеки из первого аргумента
    (чеки / позиции) ДО вызова. detach_items переносит позиции, и после вызова
    исходный чек уже не виден ни из позиций, ни из результата.

    Итератор-однодневка (генератор) не читается — его съела бы проверка, а не
    функция; тогда остаётся только результат."""
    from django.db.models import QuerySet

    first = ctx.args[0] if ctx.args else None
    if isinstance(first, (list, tuple, set, frozenset, QuerySet)):
        ctx.extra[TOUCHED_RECEIPTS_KEY] = _receipt_ids_of(first)


def _touched_receipts(ctx):
    """Чеки, затронутые вызовом (свежие из БД): запомненные до вызова +
    из ctx.result — чек, {ключ: чек}, список чеков или оплат позиций."""
    from myprofile.models import Receipt

    ids = set(ctx.extra.get(TOUCHED_RECEIPTS_KEY, ()))
    result = ctx.result
    if isinstance(result, dict):
        result = result.values()
    elif not isinstance(result, (list, tuple, set, frozenset)):
        result = [result]
    ids |= _receipt_ids_of(result)
    return list(Receipt.objects.filter(pk__in=ids).order_by("pk"))


@contract(severity=Severity.WARNING)
def receipt_total_matches_items(ctx):
    """Сумма чека Inter Cargo = Σ item_price его позиций.

    Чеки Di.Buyer не проверяются: их сумма — 0 по правилу receipt_total
    (оплату принимает партнёр)."""
    from myprofile.models import Receipt
    from myprofile.receipt_money import receipt_total

    bad = []
    for r in _touched_receipts(ctx):
        if r.source != Receipt.SOURCE_CARGO:
            continue
        items_sum = receipt_total(r)
        if r.total_price != items_sum:
            bad.append({"receipt_id": r.pk, "receipt_number": r.receipt_number,
                        "total_price": str(r.total_price), "items_sum": str(items_sum)})
    require(
        not bad,
        "Сумма чека ≠ Σ цен позиций: "
        + ", ".join(f"{b['receipt_number']} ({b['total_price']} ≠ {b['items_sum']})" for b in bad),
        receipts=bad,
    )


@contract(severity=Severity.WARNING)
def receipt_paid_flag_matches_due(ctx):
    """is_paid чека Inter Cargo ⇔ к оплате 0 ₸ (amount_due по позициям).

    Не проверяются (is_paid у них не выводится из оплат, см.
    receipt_money.refresh_paid_state): чеки Di.Buyer и чеки с нулевой суммой."""
    from myprofile.models import Receipt
    from myprofile.receipt_money import amount_due, receipt_total

    bad = []
    for r in _touched_receipts(ctx):
        if r.source != Receipt.SOURCE_CARGO or receipt_total(r) <= 0:
            continue
        due = amount_due(r)
        if r.is_paid != (due == 0):
            bad.append({"receipt_id": r.pk, "receipt_number": r.receipt_number,
                        "is_paid": r.is_paid, "amount_due": str(due)})
    require(
        not bad,
        "Флаг «оплачен» расходится с остатком к оплате: "
        + ", ".join(f"{b['receipt_number']} (is_paid={b['is_paid']}, к оплате {b['amount_due']})"
                    for b in bad),
        receipts=bad,
    )


RECEIPT_MONEY_CONTRACTS = [receipt_total_matches_items, receipt_paid_flag_matches_due]


# ─────────────────────────────────────────────────────
# Контракт печати
# ─────────────────────────────────────────────────────

@contract(severity=Severity.CRITICAL)
def print_run_has_no_foreign_items(ctx):
    """В печать выбранных ПВЗ не должно попасть ни одной позиции другого ПВЗ.

    Ожидает в ctx.extra:
        selected_pickup_names: список/множество строк-меток выбранных ПВЗ;
        printed: список dict с ключом 'pickup' (метка ПВЗ позиции/чека).
    """
    selected = set(ctx.extra.get("selected_pickup_names", []))
    printed = ctx.extra.get("printed", [])
    foreign = [e for e in printed if e.get("pickup") not in selected]
    require(
        not foreign,
        f"В печать ПВЗ {sorted(selected)} попали чужие позиции: {foreign}",
        selected=sorted(selected), foreign=foreign,
    )


# ─────────────────────────────────────────────────────
# Хелперы интеграции во вьюхи печати (read-only, не блокируют)
# ─────────────────────────────────────────────────────

def split_foreign_print_checks(selected_pickup_names, checks, function_name="print_documents_view.print_checks"):
    """Проверяет печать на чужие ПВЗ: возвращает (к печати, исключённые).

    Нарушение журналируется. Чек чужого ПВЗ не печатается для выбранного ПВЗ,
    но и не теряется молча — вызывающая вьюха показывает его оператору.
    Не бросает исключений (печать read-only).
    """
    from . import runtime

    selected = set(selected_pickup_names)
    printed = [{"username": c.get("username"), "pickup": c.get("address")} for c in checks]
    ctx = ExecutionContext(extra={"selected_pickup_names": list(selected), "printed": printed})
    violations = run_contracts([print_run_has_no_foreign_items], ctx)
    for v in violations:
        v.function = function_name
        runtime.record_violation(v)
    if not violations:
        return checks, []
    return ([c for c in checks if c.get("address") in selected],
            [c for c in checks if c.get("address") not in selected])


def validate_receipt_readonly(receipt, function_name, contracts=None):
    """Гоняет read-only контракты по одному чеку и журналит нарушения.

    Не блокирует (вьюхи печати ничего не меняют). Возвращает список нарушений.
    """
    from . import runtime

    if contracts is None:
        contracts = [
            all_items_belong_to_receipt_owner,
            receipt_pickup_label_matches_authoritative,
            receipt_tracks_pickup_homogeneous,
        ]
    ctx = ExecutionContext(result=receipt)
    violations = run_contracts(contracts, ctx)
    for v in violations:
        v.function = function_name
        runtime.record_violation(v)
    return violations
