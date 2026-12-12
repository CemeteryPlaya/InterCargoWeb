"""
Ядро валидации жизненного цикла чека (Receipt).

Маршрут:
    pending → in_delivery → delivered_pvz → accepted_pvz → claimed
                  │                │               │
                  │                └───────────────►│ (прямая выдача)
                  │                                 │
                  └─────────────────────────────────┘ (выдача водителем)
                               ▲                │
                               │                │
                               └────────────────┘  (возврат на сортировку)

Ответвления:
    delivered_pvz → pending   (возврат на сортировочный склад)
    accepted_pvz  → pending   (возврат на сортировочный склад)

Правила:
    - 1 чек принадлежит максимум 1 доставке (Receipt.delivery)
    - 1 чек, принятый в доставку, проходит ровно 1 приёмку на ПВЗ
    - Переходы строго ограничены графом VALID_TRANSITIONS
"""

import logging
from django.utils import timezone

from myprofile.execution_validator import validate_execution
from myprofile.execution_validator.receipt_contracts import (
    RECEIPT_MONEY_CONTRACTS, remember_touched_receipts,
)

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────
# Статусы и граф переходов
# ─────────────────────────────────────────────────────

STATUS_CHOICES = [
    ('pending', 'Ожидает доставки'),
    ('in_delivery', 'В доставке'),
    ('delivered_pvz', 'Доставлено на ПВЗ'),
    ('accepted_pvz', 'Принято на склад ПВЗ'),
    ('claimed', 'Выдано клиенту'),
]

VALID_TRANSITIONS = {
    'pending':       ['in_delivery'],
    'in_delivery':   ['delivered_pvz', 'claimed'],        # claimed — выдача водителем (дом)
    'delivered_pvz': ['accepted_pvz', 'claimed', 'pending'],
    'accepted_pvz':  ['claimed', 'pending'],
    'claimed':       [],
}

STATUS_DISPLAY = dict(STATUS_CHOICES)


# ─────────────────────────────────────────────────────
# Клиентский статус чека (для отображения клиенту)
# ─────────────────────────────────────────────────────
# Клиент видит чек 4 этапами, выводимыми из статусов его трек-кодов.
# Берётся самый "ранний" (низший) статус среди связанных трек-кодов —
# чек отображается тем этапом, до которого добрались ещё не все посылки.

# Маппинг TrackCode.status → клиентский статус чека.
TRACK_TO_CLIENT_STATUS = {
    'delivered':   'sorting',      # Доставлено на сортировочный склад
    'shipping_pp': 'in_delivery',  # В доставке
    'ready':       'not_issued',   # Доставлено на ПВЗ
    'claimed':     'issued',       # Выдано клиенту
}

# Иерархия клиентских статусов (от "раннего" к "позднему").
CLIENT_STATUS_ORDER = ['sorting', 'in_delivery', 'not_issued', 'issued']

CLIENT_STATUS_DISPLAY = {
    'sorting':     'На сортировочном пункте',
    'in_delivery': 'В доставке',
    'not_issued':  'Не выдано',
    'issued':      'Выдано',
}


def derive_client_status_from_tracks(receipt):
    """Возвращает клиентский статус чека по статусам его трек-кодов.

    Берётся самый "ранний" статус среди связанных трек-кодов:
        delivered    → 'sorting'      (На сортировочном пункте)
        shipping_pp  → 'in_delivery'  (В доставке)
        ready        → 'not_issued'   (Не выдано)
        claimed      → 'issued'       (Выдано)

    Если хотя бы один трек имеет статус вне диапазона [delivered..claimed]
    (например, ещё не доехал до сортировочного склада) — возвращает None.
    Если у чека вообще нет привязанных трек-кодов — None.
    """
    track_statuses = list(
        receipt.items
        .filter(track_code__isnull=False)
        .values_list('track_code__status', flat=True)
    )
    if not track_statuses:
        return None

    mapped = []
    for ts in track_statuses:
        client = TRACK_TO_CLIENT_STATUS.get(ts)
        if client is None:
            # Хотя бы один трек ниже 'delivered' — статус неопределён.
            return None
        mapped.append(client)

    # Самый "ранний" (наименьший индекс) — это и есть статус чека целиком.
    min_idx = min(CLIENT_STATUS_ORDER.index(s) for s in mapped)
    return CLIENT_STATUS_ORDER[min_idx]


def apply_client_status_from_tracks(receipt, save=True):
    """Пересчитывает клиентский статус чека из его трек-кодов и синхронизирует
    флаг ``is_claimed`` / ``claimed_at`` (чек считается выданным только когда
    все его трек-коды в статусе 'claimed').

    Возвращает рассчитанный клиентский статус (или None — если он не
    определён, см. ``derive_client_status_from_tracks``).
    """
    from django.utils import timezone as _tz

    client_status = derive_client_status_from_tracks(receipt)
    if client_status is None:
        return None

    update_fields = []
    target_is_claimed = (client_status == 'issued')
    if receipt.is_claimed != target_is_claimed:
        receipt.is_claimed = target_is_claimed
        update_fields.append('is_claimed')
        if target_is_claimed and not receipt.claimed_at:
            receipt.claimed_at = _tz.now()
            update_fields.append('claimed_at')

    if save and update_fields:
        receipt.save(update_fields=update_fields)

    return client_status


# ─────────────────────────────────────────────────────
# Исключения
# ─────────────────────────────────────────────────────

class ReceiptLifecycleError(Exception):
    """Нарушение правил жизненного цикла чека."""
    pass


# ─────────────────────────────────────────────────────
# Валидация
# ─────────────────────────────────────────────────────

def validate_transition(receipt, target_status):
    """
    Проверяет, допустим ли переход чека в target_status.
    Бросает ReceiptLifecycleError при нарушении.
    """
    current = receipt.status
    allowed = VALID_TRANSITIONS.get(current, [])
    if target_status not in allowed:
        raise ReceiptLifecycleError(
            f"Чек {receipt.receipt_number}: переход "
            f"'{STATUS_DISPLAY.get(current, current)}' → "
            f"'{STATUS_DISPLAY.get(target_status, target_status)}' запрещён."
        )


def validate_single_delivery(receipt, delivery_history):
    """
    Проверяет, что чек ещё не привязан к другой доставке.
    """
    if receipt.delivery_id and receipt.delivery_id != delivery_history.id:
        raise ReceiptLifecycleError(
            f"Чек {receipt.receipt_number} уже привязан к доставке #{receipt.delivery_id}."
        )


# ─────────────────────────────────────────────────────
# Переходы (основной маршрут)
# ─────────────────────────────────────────────────────

def take_into_delivery(receipts, delivery_history, actor):
    """
    pending → in_delivery
    Привязывает чеки к доставке. Гарантирует: 1 чек = 1 доставка.
    """
    from myprofile.models import Receipt

    receipt_list = list(receipts)
    if not receipt_list:
        return

    # Валидация
    for receipt in receipt_list:
        validate_transition(receipt, 'in_delivery')
        validate_single_delivery(receipt, delivery_history)

    # Применение
    Receipt.objects.filter(
        id__in=[r.id for r in receipt_list]
    ).update(status='in_delivery', delivery=delivery_history)

    logger.info(
        "take_into_delivery: %d чеков → in_delivery, доставка #%s, actor=%s",
        len(receipt_list), delivery_history.id, actor,
    )


def complete_delivery_to_pvz(receipts, actor):
    """
    in_delivery → delivered_pvz
    Доставка завершена, товар на ПВЗ.
    """
    from myprofile.models import Receipt

    receipt_list = list(receipts)
    if not receipt_list:
        return

    for receipt in receipt_list:
        validate_transition(receipt, 'delivered_pvz')

    Receipt.objects.filter(
        id__in=[r.id for r in receipt_list]
    ).update(status='delivered_pvz')

    logger.info(
        "complete_delivery_to_pvz: %d чеков → delivered_pvz, actor=%s",
        len(receipt_list), actor,
    )


def accept_at_pvz(receipts, actor):
    """
    delivered_pvz → accepted_pvz
    Товар принят и отсортирован на складе ПВЗ.
    """
    from myprofile.models import Receipt

    receipt_list = list(receipts)
    if not receipt_list:
        return

    for receipt in receipt_list:
        validate_transition(receipt, 'accepted_pvz')

    now = timezone.now()
    Receipt.objects.filter(
        id__in=[r.id for r in receipt_list]
    ).update(
        status='accepted_pvz',
        is_accepted_pp=True,
        accepted_pp_at=now,
        accepted_pp_by=actor,
    )

    logger.info(
        "accept_at_pvz: %d чеков → accepted_pvz, actor=%s",
        len(receipt_list), actor,
    )


# Контракты денег (WARNING) журналируют расхождения, не откатывая выдачу/вынос.
# atomic=False: транзакцию открывают сами функции; лишний atomic вокруг них не нужен.
# remember_touched_receipts запоминает чеки аргумента до вызова (исходный чек
# detach_items после переноса из результата не виден).
@validate_execution(pre=[remember_touched_receipts], post=RECEIPT_MONEY_CONTRACTS, atomic=False)
def issue_to_client(receipts, actor, *, refund_overpaid=False):
    """
    (delivered_pvz | accepted_pvz | in_delivery) → claimed
    Выдача клиенту. Допускается из нескольких состояний:
    - accepted_pvz — стандартная выдача на ПВЗ
    - delivered_pvz — прямая выдача без приёмки на склад
    - in_delivery — выдача водителем при доставке на дом

    Деньги — через оплаты по позициям (receipt_money.settle_receipt): остаток
    каждой позиции записывается как оплата «при выдаче». Переплата — сторно
    (возврат клиенту наличными) только при refund_overpaid=True: его передаёт
    экран выдачи пакета, где оператор видит «Вернуть клиенту». Иначе переплата
    остаётся на позициях, чек — «Требует внимания». is_paid выводится из записей.
    """
    receipt_list = list(receipts)
    if not receipt_list:
        return

    for receipt in receipt_list:
        validate_transition(receipt, 'claimed')

    _settle_and_claim(receipt_list, actor, refund_overpaid=refund_overpaid)

    logger.info(
        "issue_to_client: %d чеков → claimed, actor=%s",
        len(receipt_list), actor,
    )


def force_issue(receipts, actor, *, refund_overpaid=False):
    """Выдача клиенту без проверки перехода — запасная ветка после
    ReceiptLifecycleError (чек в неожиданном статусе) и сервисная отметка
    «Выдано». Деньги — так же, как в issue_to_client."""
    receipt_list = list(receipts)
    if not receipt_list:
        return None
    _settle_and_claim(receipt_list, actor, refund_overpaid=refund_overpaid)
    logger.info(
        "force_issue: %d чеков → claimed, actor=%s",
        len(receipt_list), actor,
    )
    return None


def _settle_and_claim(receipt_list, actor, *, refund_overpaid=False):
    """Расчёт при выдаче + статус «выдан».

    - Чек Inter Cargo с суммой > 0 — settle_receipt(method='on_issue',
      refund_overpaid): невозвращённая переплата — «Требует внимания».
    - Бесплатный чек Inter Cargo (сумма 0) и чек Di.Buyer — is_paid=True без
      записей оплат, как раньше (Di.Buyer выдаётся только после отметки
      партнёра об оплате — partner_issue_error; другого источника is_paid нет).

    Чеки обрабатываются по возрастанию pk: параллельные выдачи с
    пересекающимися чеками блокируют строки в одном порядке (без дедлоков).
    """
    from django.db import transaction
    from myprofile.models import Receipt, ReceiptItemPayment
    from myprofile.receipt_money import (
        receipt_total, set_paid_flag_without_payments, settle_receipt,
    )

    created_by = actor if getattr(actor, 'pk', None) else None
    now = timezone.now()
    with transaction.atomic():
        for receipt in sorted(receipt_list, key=lambda r: r.pk):
            if receipt.source == Receipt.SOURCE_CARGO and receipt_total(receipt) > 0:
                settle_receipt(receipt, method=ReceiptItemPayment.METHOD_ON_ISSUE,
                               actor=created_by, refund_overpaid=refund_overpaid)
            else:
                set_paid_flag_without_payments(receipt, True)

        Receipt.objects.filter(
            id__in=[r.id for r in receipt_list]
        ).update(
            status='claimed',
            is_claimed=True,
            claimed_at=now,
        )


# ─────────────────────────────────────────────────────
# Ответвления
# ─────────────────────────────────────────────────────

def return_to_sorting(receipts, actor):
    """
    (accepted_pvz | delivered_pvz) → pending
    Возврат товара на сортировочный склад.
    Отвязывает чек от доставки, сбрасывает приёмку.
    """
    from myprofile.models import Receipt

    receipt_list = list(receipts)
    if not receipt_list:
        return

    for receipt in receipt_list:
        validate_transition(receipt, 'pending')

    Receipt.objects.filter(
        id__in=[r.id for r in receipt_list]
    ).update(
        status='pending',
        delivery=None,
        is_accepted_pp=False,
        accepted_pp_at=None,
        accepted_pp_by=None,
        needs_attention=False,
        attention_reason='',
        attention_added_by=None,
        attention_pickup='',
        attention_at=None,
    )

    logger.info(
        "return_to_sorting: %d чеков → pending, actor=%s",
        len(receipt_list), actor,
    )


@validate_execution(pre=[remember_touched_receipts], post=RECEIPT_MONEY_CONTRACTS, atomic=False)
def detach_items(items, *, reason, actor):
    """Выносит позиции недовезённых посылок из их чеков (spec §5.5).

    Посылка не поехала со своим чеком (водитель не взял, на ПВЗ её нет):
    - позиции группируются по исходному чеку; чек pending не меняется — позиция
      уже в pending-чеке своего ключа;
    - выносятся все позиции не-pending чека → чек целиком возвращается на
      сортировку (return_to_sorting), пустой чек не создаётся. Для чека
      in_delivery такой переход запрещён — ReceiptLifecycleError, ничего не меняется;
    - иначе каждая позиция уходит в pending-чек ключа receipt_key(трек): старший
      существующий или новый (номер и QR — при создании). item_rate/item_price не
      меняются, оплаты (ReceiptItemPayment) едут с позицией. Позиция без трека
      или владельца остаётся на месте.
    Оба чека пересчитываются (Σ item_price) и получают refresh_paid_state.
    Ограничение D4 здесь снято явно: из уехавшего чека позицию вынимать можно.

    Возвращает {item_id: чек, где позиция теперь лежит}.
    """
    from collections import defaultdict

    from django.db import transaction
    from myprofile.models import Receipt
    from myprofile.receipt_money import refresh_paid_state
    from myprofile.receipt_pickup import move_item_to_pending_receipt, receipt_key
    from myprofile.signals import _recalc_receipt_safe

    by_receipt = defaultdict(dict)
    for item in items:
        by_receipt[item.receipt_id][item.pk] = item
    result = {}
    if not by_receipt:
        return result

    with transaction.atomic():
        sources = list(Receipt.objects.select_for_update()
                       .filter(pk__in=list(by_receipt)).order_by('pk'))
        touched = set()
        for receipt in sources:
            group = by_receipt[receipt.pk]
            if receipt.status == 'pending':
                result.update((pk, receipt) for pk in group)
                continue
            if receipt.items.count() == len(group):
                return_to_sorting([receipt], actor)
                receipt.refresh_from_db()
                result.update((pk, receipt) for pk in group)
                logger.info(
                    "detach_items: чек %s возвращён на сортировку целиком (%d поз.), "
                    "причина: %s, actor=%s",
                    receipt.receipt_number, len(group), reason, actor,
                )
                continue
            for item in group.values():
                track = item.track_code
                if track is None or track.owner_id is None:
                    result[item.pk] = receipt
                    continue
                date = receipt_key(track, default_date=receipt.created_at)[1]
                target = move_item_to_pending_receipt(
                    item, date, receipt.price_per_kg, exclude_ids=(receipt.pk,))
                result[item.pk] = target
                touched.update((receipt.pk, target.pk))
                logger.info(
                    "detach_items: позиция %s (%s) из чека %s → чек %s, причина: %s, actor=%s",
                    item.pk, track.track_code, receipt.receipt_number,
                    target.receipt_number, reason, actor,
                )

        # Исходный чек не пустеет (иначе — return_to_sorting выше), поэтому
        # _recalc_receipt_safe не удаляет чек с оплаченными позициями.
        for receipt in Receipt.objects.filter(pk__in=list(touched)).order_by('pk'):
            _recalc_receipt_safe(receipt)
            refresh_paid_state(receipt)

        fresh = Receipt.objects.in_bulk({r.pk for r in result.values()})
    return {item_pk: fresh[r.pk] for item_pk, r in result.items()}


# ─────────────────────────────────────────────────────
# Хелперы
# ─────────────────────────────────────────────────────

def get_receipts_for_tracks(track_ids):
    """
    Возвращает QuerySet чеков, связанных с указанными трек-кодами
    через ReceiptItem.
    """
    from myprofile.models import Receipt
    return Receipt.objects.filter(
        items__track_code_id__in=track_ids
    ).distinct()


def safe_transition(receipt, target_status):
    """
    Проверяет, допустим ли переход. Возвращает True/False без исключений.
    """
    current = receipt.status
    return target_status in VALID_TRANSITIONS.get(current, [])


# ─────────────────────────────────────────────────────
# Клиентский статус чека (derived из статусов трек-кодов)
# ─────────────────────────────────────────────────────
#
# Лицевой статус, который видит клиент в личном кабинете. Вычисляется
# из статусов трек-кодов внутри чека по правилу "по самой ранней позиции":
#
#   TrackCode.status               →  Receipt.client_status
#   ─────────────────────────────     ──────────────────────────
#   delivered    (на сорт. складе) →  'sorting'      (На сортировочном пункте)
#   shipping_pp  (в доставке)      →  'in_delivery'  (В доставке)
#   ready        (на ПВЗ)          →  'not_issued'   (Не выдано)
#   claimed      (выдано клиенту)  →  'issued'       (Выдано)
#
# Иерархия: sorting → in_delivery → not_issued → issued.
# Если хотя бы один трек-код имеет статус ниже 'delivered'
# (т.е. ещё не дошёл до сортировочного склада), возвращается None —
# чек считается не готовым к показу клиентского статуса.

TRACK_TO_CLIENT_STATUS = {
    'delivered':   'sorting',
    'shipping_pp': 'in_delivery',
    'ready':       'not_issued',
    'claimed':     'issued',
}

CLIENT_STATUS_ORDER = ['sorting', 'in_delivery', 'not_issued', 'issued']

CLIENT_STATUS_DISPLAY = {
    'sorting':     'На сортировочном пункте',
    'in_delivery': 'В доставке',
    'not_issued':  'Не выдано',
    'issued':      'Выдано',
}

CLIENT_STATUS_CHOICES = [
    (code, CLIENT_STATUS_DISPLAY[code]) for code in CLIENT_STATUS_ORDER
]


def derive_client_status_from_tracks(receipt):
    """Возвращает клиентский статус чека по статусам его трек-кодов.

    Берёт "самый ранний" (наименьший по иерархии) статус среди трек-кодов
    чека. Если хотя бы один трек ниже 'delivered' — возвращает None.
    Если у чека вовсе нет связанных трек-кодов — также возвращает None.
    """
    track_statuses = list(
        receipt.items
        .filter(track_code__isnull=False)
        .values_list('track_code__status', flat=True)
    )
    if not track_statuses:
        return None

    mapped = []
    for ts in track_statuses:
        client_status = TRACK_TO_CLIENT_STATUS.get(ts)
        if client_status is None:
            # Трек-код ниже 'delivered' (или нераспознанный статус) —
            # чек ещё не готов к клиентскому отображению.
            return None
        mapped.append(client_status)

    min_index = min(CLIENT_STATUS_ORDER.index(s) for s in mapped)
    return CLIENT_STATUS_ORDER[min_index]


def apply_client_status(receipt):
    """Вычисляет клиентский статус чека и проставляет его на чек.

    Возвращает вычисленный статус (или None). Сохраняет только если статус
    изменился. Не трогает внутренний lifecycle-`status` чека — это отдельное
    лицевое поле `client_status`.
    """
    new_status = derive_client_status_from_tracks(receipt)
    if receipt.client_status == new_status:
        return new_status
    receipt.client_status = new_status or ''
    receipt._allow_content_update = True
    receipt.save(update_fields=['client_status'])
    return new_status
