"""Единый расчёт сумм чеков: сумма чека = Σ item_price его позиций.

Все экраны берут цену трека/чека отсюда, а не пересчитывают по price_per_kg.
"""
from decimal import Decimal, ROUND_HALF_UP

from myprofile.execution_validator import validate_execution
from myprofile.execution_validator.receipt_contracts import RECEIPT_MONEY_CONTRACTS

ZERO = Decimal('0')

# Причина пометки чека «требует внимания», когда у оплаченной позиции изменился вес
ATTENTION_PAID_WEIGHT = 'Изменён вес оплаченной посылки'
# Причины «требует внимания» при невозвращённой переплате (settle_receipt)
ATTENTION_OVERPAID = 'Переплата %(amount)s ₸ — вернуть клиенту'
ATTENTION_OVERPAID_BANK = 'Переплата картой — вернуть через банк'


def round_tenge(value):
    """Округление до целого тенге (half-up)."""
    return Decimal(value).quantize(Decimal('1'), rounding=ROUND_HALF_UP)


def split_amount_by_weight(total, weights):
    """Делит сумму в целых ₸ пропорционально весам; Σ == total.

    Первые n-1 долей — round_tenge(total * w / Σw), последняя — остаток.
    При нулевом суммарном весе делит поровну.
    """
    weights = [Decimal(w) for w in weights]
    n = len(weights)
    if n == 0:
        return []
    total = round_tenge(total)
    weight_sum = sum(weights, ZERO)
    parts = []
    for w in weights[:-1]:
        share = (w / weight_sum) if weight_sum > 0 else (Decimal(1) / n)
        parts.append(round_tenge(total * share))
    parts.append(total - sum(parts, ZERO))
    return parts


def receipt_total(receipt):
    """Сумма чека = Σ item_price позиций (0 для чеков Di.Buyer)."""
    from myprofile.models import Receipt
    if receipt.source == Receipt.SOURCE_DIBUYER:
        return ZERO
    return sum((i.item_price or ZERO for i in receipt.items.all()), ZERO)


def item_price_for_display(item):
    """Цена позиции для экранов: item_price (0 для позиций чеков Di.Buyer)."""
    from myprofile.models import Receipt
    if item.receipt.source == Receipt.SOURCE_DIBUYER:
        return ZERO
    return item.item_price or ZERO


def estimate_track_price(track, *, partner, effective_rate):
    """Оценка цены трека, которого ещё нет в чеке."""
    if partner:
        return ZERO
    from myprofile.views.utils import client_track_rate
    rate = track.rate_override
    if rate is None:
        rate = client_track_rate(track, effective_rate)
    return round_tenge((track.weight or ZERO) * rate)


def track_prices(tracks, *, partner_ids):
    """{track_id: (цена, is_estimate)}: цена позиции, если трек в чеке, иначе оценка."""
    from myprofile.models import ReceiptItem
    from myprofile.views.utils import get_global_price_per_kg, get_user_discount

    tracks = list(tracks)
    ids = [t.id for t in tracks]
    item_prices = {}
    if ids:
        for tid, price in ReceiptItem.objects.filter(
                track_code_id__in=ids).values_list('track_code_id', 'item_price'):
            item_prices[tid] = price or ZERO

    base = None
    rates = {}
    result = {}
    for t in tracks:
        if t.id in item_prices:
            result[t.id] = (item_prices[t.id], False)
            continue
        if t.id in partner_ids:
            result[t.id] = (ZERO, True)
            continue
        if base is None:
            base = get_global_price_per_kg()
        owner_id = t.owner_id
        if owner_id not in rates:
            rates[owner_id] = base - get_user_discount(t.owner) if owner_id else base
        result[t.id] = (estimate_track_price(t, partner=False, effective_rate=rates[owner_id]), True)
    return result


# ── Оплаты по позициям ──────────────────────────────────────────────────────
# Σ оплат позиции = Σ ReceiptItemPayment.amount (сторно — отрицательные записи).
# Позиция без цены (item_price = 0: rate_override, Di.Buyer) в долг не входит.

def _sum_amount(qs):
    from django.db.models import Sum
    return qs.aggregate(s=Sum('amount'))['s'] or ZERO


def item_paid(item):
    """Сколько ₸ оплачено по позиции (с учётом сторно)."""
    return _sum_amount(item.payments.all())


def item_due(item):
    """Остаток к оплате по позиции: max(item_price − оплачено, 0)."""
    return max((item.item_price or ZERO) - item_paid(item), ZERO)


def item_overpaid(item):
    """Переплата по позиции: max(оплачено − item_price, 0)."""
    return max(item_paid(item) - (item.item_price or ZERO), ZERO)


def _item_rows(receipt):
    """[(item, price, paid)] позиций чека одним запросом.

    Цена позиции чека Di.Buyer считается 0 (как в receipt_total).
    """
    from django.db.models import DecimalField, Sum, Value
    from django.db.models.functions import Coalesce
    from myprofile.models import Receipt
    dibuyer = receipt.source == Receipt.SOURCE_DIBUYER
    items = receipt.items.annotate(
        paid_sum=Coalesce(Sum('payments__amount'), Value(ZERO),
                          output_field=DecimalField(max_digits=12, decimal_places=0)),
    ).order_by('id')
    return [(i, ZERO if dibuyer else (i.item_price or ZERO), i.paid_sum or ZERO) for i in items]


def paid_total(receipt):
    """Σ оплат по всем позициям чека."""
    return sum((paid for _i, _price, paid in _item_rows(receipt)), ZERO)


def amount_due(receipt):
    """К оплате по чеку: Σ max(цена − оплачено, 0) по позициям."""
    return sum((max(price - paid, ZERO) for _i, price, paid in _item_rows(receipt)), ZERO)


def overpaid(receipt):
    """Переплата по чеку: Σ max(оплачено − цена, 0) по позициям."""
    return sum((max(paid - price, ZERO) for _i, price, paid in _item_rows(receipt)), ZERO)


def refresh_paid_state(receipt):
    """Выставляет Receipt.is_paid = (amount_due == 0) — единственное место, где
    is_paid чека Inter Cargo меняется.

    Чеки Di.Buyer (оплата партнёру) и чеки с нулевой суммой не трогаются.
    paid_at — момент перехода в «оплачен»; при возврате в «не оплачен» — None.
    """
    from django.utils import timezone
    from myprofile.models import Receipt
    if receipt.source != Receipt.SOURCE_CARGO:
        return
    rows = _item_rows(receipt)
    total = sum((price for _i, price, _paid in rows), ZERO)
    if total <= 0:
        return
    due = sum((max(price - paid, ZERO) for _i, price, paid in rows), ZERO)
    is_paid = due == 0
    # Берём текущее состояние из БД: экземпляр мог устареть.
    receipt.refresh_from_db(fields=['is_paid', 'paid_at'])
    if receipt.is_paid == is_paid:
        return
    receipt.is_paid = is_paid
    receipt.paid_at = timezone.now() if is_paid else None
    receipt.save(update_fields=['is_paid', 'paid_at'])


def _lock_and_refresh(receipts):
    """Блокирует затронутые чеки и пересчитывает их is_paid (внутри atomic)."""
    from myprofile.models import Receipt
    by_pk = {}
    for r in receipts:
        by_pk.setdefault(r.pk, r)
    if not by_pk:
        return
    # Блокировки — по возрастанию pk: параллельные оплаты не дедлочатся.
    list(Receipt.objects.select_for_update().filter(pk__in=list(by_pk))
         .order_by('pk').values_list('pk', flat=True))
    for pk in sorted(by_pk):
        refresh_paid_state(by_pk[pk])


def _check_method(method):
    from myprofile.models import ReceiptItemPayment
    valid = {m for m, _label in ReceiptItemPayment.METHOD_CHOICES}
    if method not in valid:
        raise ValueError(f"Неизвестный способ оплаты: {method!r}")


# atomic=False: контракты WARNING (не откатывают), а своя транзакция у функции уже
# есть — декоратор не добавляет точку сохранения и не меняет её семантику.
@validate_execution(post=RECEIPT_MONEY_CONTRACTS, atomic=False)
def record_payment(allocations, *, method, actor=None, epay_payment=None, note=''):
    """Записывает оплаты [(позиция, сумма)] и пересчитывает is_paid затронутых чеков.

    Нулевые суммы пропускаются; отрицательная сумма — сторно.
    """
    from django.db import transaction
    from myprofile.models import ReceiptItemPayment
    _check_method(method)
    created = []
    with transaction.atomic():
        for item, amount in allocations:
            amount = Decimal(amount)
            if amount == 0:
                continue
            created.append(ReceiptItemPayment.objects.create(
                item=item, amount=amount, method=method,
                epay_payment=epay_payment, created_by=actor, note=note,
            ))
        _lock_and_refresh(p.item.receipt for p in created)
    return created


def _bank_refund_item_ids(item_ids):
    """id позиций, переплату которых возвращает банк, а не ПВЗ наличными: среди их
    действующих оплат есть оплата картой из платежа с amount_mismatch (двойное
    списание и т.п. — разбор и возврат через банк)."""
    from myprofile.models import ReceiptItemPayment
    if not item_ids:
        return set()
    return set(ReceiptItemPayment.objects.filter(
        item_id__in=list(item_ids), method=ReceiptItemPayment.METHOD_CARD, amount__gt=0,
        reversal__isnull=True, epay_payment__amount_mismatch=True,
    ).values_list('item_id', flat=True))


def overpaid_by_route(receipt):
    """Переплата по чеку, разделённая по способу возврата: (наличными, через банк).

    «Через банк» — переплата позиций с оплатой картой из платежа с расхождением
    (_bank_refund_item_ids): её нельзя отдавать наличными — вернёт банк."""
    over = [(item, paid - price) for item, price, paid in _item_rows(receipt) if paid > price]
    bank_ids = _bank_refund_item_ids([item.pk for item, _a in over])
    cash = sum((a for item, a in over if item.pk not in bank_ids), ZERO)
    bank = sum((a for item, a in over if item.pk in bank_ids), ZERO)
    return cash, bank


def _flag_unrefunded_overpaid(receipt):
    """Переплата осталась на позициях (не возвращена при расчёте) — чек получает
    «Требует внимания» с причиной: вернуть клиенту наличными или через банк.

    Чек уже «Требует внимания» с непустой причиной — причину не трогаем: по
    точному тексту причины работают другие экраны (ATTENTION_PAID_WEIGHT,
    «Возвращено со склада ПВЗ»), флаг и так стоит."""
    from django.db.models import Q
    from django.utils import timezone
    from myprofile.models import Receipt
    cash, bank = overpaid_by_route(receipt)
    reasons = []
    if cash > 0:
        reasons.append(ATTENTION_OVERPAID % {'amount': int(cash)})
    if bank > 0:
        reasons.append(ATTENTION_OVERPAID_BANK)
    if not reasons:
        return
    (Receipt.objects.filter(pk=receipt.pk)
     .exclude(Q(needs_attention=True) & ~Q(attention_reason=''))
     .update(needs_attention=True, attention_reason='; '.join(reasons)[:100],
             attention_at=timezone.now()))


def settle_receipt(receipt, *, method, actor=None, note='', refund_overpaid=False):
    """Закрывает расчёт по чеку: остаток каждой позиции записывается оплатой.

    Переплата возвращается клиенту наличными (сторно-запись) только при
    refund_overpaid=True — на экране выдачи пакета, где оператор видит
    «Вернуть клиенту». И даже тогда переплата позиций с оплатой картой из
    платежа с расхождением не возвращается наличными (её возвращает банк).
    Невозвращённая переплата остаётся на позициях, чек получает «Требует
    внимания» (_flag_unrefunded_overpaid).

    Возвращает чистую сумму операции (> 0 — получить с клиента, < 0 — вернуть).
    Чеки Di.Buyer не трогаются (оплату принимает партнёр) — возвращается 0.
    """
    from django.db import transaction
    from myprofile.models import Receipt
    if receipt.source != Receipt.SOURCE_CARGO:
        return ZERO
    with transaction.atomic():
        # Блокируем чек до расчёта остатков: параллельная оплата не задвоится.
        list(Receipt.objects.select_for_update().filter(pk=receipt.pk).values_list('pk', flat=True))
        rows = _item_rows(receipt)
        bank_ids = (_bank_refund_item_ids([i.pk for i, price, paid in rows if paid > price])
                    if refund_overpaid else set())
        allocations = []
        for item, price, paid in rows:
            if paid < price or (paid > price and refund_overpaid and item.pk not in bank_ids):
                item.receipt = receipt
                allocations.append((item, price - paid))
        if allocations:
            record_payment(allocations, method=method, actor=actor, note=note)
        else:
            # Долга нет, но флаг мог разойтись с оплатами — выравниваем.
            refresh_paid_state(receipt)
        _flag_unrefunded_overpaid(receipt)
    return sum((amount for _item, amount in allocations), ZERO)


def set_paid_flag_without_payments(receipt, paid):
    """is_paid для чека, у которого он не выводится из оплат по позициям:
    чек Di.Buyer или чек Inter Cargo с нулевой суммой (бесплатный).

    Для остальных чеков ничего не делает (их is_paid — refresh_paid_state).
    Возвращает True, если флаг изменился.
    """
    from django.utils import timezone
    from myprofile.models import Receipt
    if receipt.source == Receipt.SOURCE_CARGO and receipt_total(receipt) > 0:
        return False
    changed = Receipt.objects.filter(pk=receipt.pk).exclude(is_paid=paid).update(
        is_paid=paid, paid_at=timezone.now() if paid else None,
    )
    if changed:
        receipt.refresh_from_db(fields=['is_paid', 'paid_at'])
    return bool(changed)


def paid_by_method(receipt, method):
    """Σ оплат чека указанным способом (с учётом сторно)."""
    from myprofile.models import ReceiptItemPayment
    return _sum_amount(ReceiptItemPayment.objects.filter(item__receipt=receipt, method=method))


def storno_payments(payments, *, actor=None, note):
    """Сторно оплат: для каждой — запись с обратной суммой (исходные не удаляются).

    Идемпотентно: уже отменённые оплаты и сами сторно-записи (amount <= 0)
    пропускаются и в результат не попадают.
    """
    from django.db import transaction
    from myprofile.models import ReceiptItemPayment
    pks = [p.pk for p in payments]
    created = []
    with transaction.atomic():
        locked = (ReceiptItemPayment.objects.select_for_update()
                  .filter(pk__in=pks).order_by('pk'))
        for p in locked:
            if p.amount <= 0 or ReceiptItemPayment.objects.filter(reverses=p).exists():
                continue
            created.append(ReceiptItemPayment.objects.create(
                item=p.item, amount=-p.amount, method=p.method,
                epay_payment=p.epay_payment, created_by=actor, note=note, reverses=p,
            ))
        _lock_and_refresh(p.item.receipt for p in created)
    return created
