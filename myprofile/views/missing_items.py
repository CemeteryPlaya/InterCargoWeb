"""Действие оператора ПВЗ «Посылки нет» (spec §5.5, §5.6).

Посылки физически нет на ПВЗ (выяснилось при приёмке или прямо при выдаче):
трек возвращается на сортировочный склад ('delivered', ждёт следующей
доставки), а его позиция с оплатами уходит в pending-чек (detach_items) —
клиент не платит за неё на ПВЗ дважды. Если клиент всё же оплачивает
недостающую посылку сейчас, оператор отмечает это галочкой: оплата «при
выдаче» пишется на позицию уже в её новом чеке.
"""
import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponseForbidden
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from myprofile.models import ExtraditionPackage, Receipt, ReceiptItem, ReceiptItemPayment
from myprofile.permissions import can
from myprofile.receipt_lifecycle import detach_items
from myprofile.receipt_money import item_due, record_payment

logger = logging.getLogger(__name__)

MISSING_REASON = 'Посылки нет на ПВЗ'
# Причина, которую ставит finish_acceptance_session (pp_acceptance.py)
ATTENTION_NOT_ACCEPTED = 'Не принято при приёмке на ПВЗ'
PAID_NOW_NOTE = 'Оплата на ПВЗ за недостающую посылку'

# Чеки, физически находящиеся на ПВЗ, — из них можно вынести недостающую посылку.
_AT_PVZ_STATUSES = ('delivered_pvz', 'accepted_pvz')


def can_mark_missing(user):
    return can(user, 'pp_acceptance', 'edit') or can(user, 'extradition', 'edit')


def operator_pickup_ids(user):
    """ПВЗ, посылки которых оператор может отмечать: None — без ограничения
    (суперпользователь, персонал is_staff), иначе {ПВЗ профиля} (или пусто)."""
    if user.is_superuser:
        return None
    profile = getattr(user, 'userprofile', None)
    if profile is None:
        return set()
    if profile.is_staff:
        return None
    return {profile.pickup_id} if profile.pickup_id else set()


_UNSET = object()


def item_in_operator_scope(user, item, pickup_ids=_UNSET):
    """Посылка позиции — на ПВЗ оператора: ПВЗ доставки трека, иначе ПВЗ чека."""
    if pickup_ids is _UNSET:
        pickup_ids = operator_pickup_ids(user)
    if pickup_ids is None:
        return True
    track = item.track_code
    pickup_id = (track.delivery_pickup_id if track else None) or item.receipt.pickup_id
    return pickup_id in pickup_ids


def missing_candidates(receipt):
    """[(трек, не_принят)] посылок чека «Не принято при приёмке на ПВЗ», которые
    ещё на ПВЗ ('ready') — для кнопки «Посылки нет» на «Требует внимания».

    не_принят: finish_acceptance_session ставит треку accepted_pp_at и чеку
    attention_at одной меткой времени — по ней непринятые треки отличаются от
    принятых. Использует prefetch items__track_code, если он есть.
    """
    if receipt.attention_reason != ATTENTION_NOT_ACCEPTED:
        return []
    result = []
    for item in receipt.items.all():
        track = item.track_code
        if track is None or track.status != 'ready':
            continue
        stamped = receipt.attention_at is not None and track.accepted_pp_at == receipt.attention_at
        result.append((track, stamped))
    return result


def not_accepted_track_ids(receipt):
    """id треков чека, не найденных при приёмке на ПВЗ (см. missing_candidates)."""
    return {track.id for track, stamped in missing_candidates(receipt) if stamped}


def _safe_next(request):
    nxt = request.POST.get('next', '')
    if nxt and url_has_allowed_host_and_scheme(
            nxt, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return nxt
    return reverse('extradition')


@login_required
@require_POST
def mark_items_missing(request):
    if not can_mark_missing(request.user):
        return HttpResponseForbidden(_("Нет доступа."))

    track_ids = [int(t) for t in request.POST.getlist('track_ids') if str(t).isdigit()]
    paid_now = request.POST.get('paid_now') == '1'
    next_url = _safe_next(request)

    # Оператор ПВЗ отмечает только посылки своего ПВЗ: хоть один чужой трек — отказ целиком
    requested = list(ReceiptItem.objects.filter(track_code_id__in=track_ids)
                     .select_related('receipt', 'track_code'))
    if any(not item_in_operator_scope(request.user, i) for i in requested):
        return HttpResponseForbidden(_("Нет доступа к посылкам другого пункта выдачи."))

    today = timezone.localdate()
    with transaction.atomic():
        # Блокируем исходные чеки, затем перепроверяем условия: параллельная
        # выдача/отметка между чтением и записью не пройдёт незамеченной.
        list(Receipt.objects.select_for_update()
             .filter(pk__in={i.receipt_id for i in requested}).order_by('pk')
             .values_list('pk', flat=True))
        items = list(
            ReceiptItem.objects
            .filter(pk__in=[i.pk for i in requested], track_code__status='ready',
                    track_code__owner__isnull=False, receipt__status__in=_AT_PVZ_STATUSES)
            .select_related('receipt', 'track_code__owner__userprofile__pickup',
                            'track_code__delivery_pickup')
            .order_by('pk')
        )
        if not items:
            messages.error(request, _("Нет посылок на ПВЗ для отметки «Посылки нет»."))
            return redirect(next_url)
        if any(not item_in_operator_scope(request.user, i) for i in items):
            return HttpResponseForbidden(_("Нет доступа к посылкам другого пункта выдачи."))

        sources = {i.receipt_id: i.receipt for i in items}
        flagged_before = {pk: not_accepted_track_ids(r) for pk, r in sources.items()}

        for item in items:
            track = item.track_code
            track.status = 'delivered'
            track.update_date = today
            track.is_accepted_pp = False
            track.accepted_pp_at = None
            track.accepted_pp_by = None
            track.log_status_change(request.user)
            track.save(skip_full_clean=True)  # откат статуса ready → delivered намеренный

        moved = detach_items(items, reason=MISSING_REASON, actor=request.user)

        # Чек, целиком вернувшийся на сортировку, не должен выдаться невыданным пакетом
        returned = [r for r in moved.values() if r.pk in sources and r.status == 'pending']
        for package in ExtraditionPackage.objects.filter(
                is_issued=False, receipts__in=returned).distinct():
            package.receipts.remove(*returned)

        # Не осталось непринятых треков — пометка «Не принято при приёмке» снимается
        for receipt in Receipt.objects.filter(
                pk__in=list(sources), needs_attention=True,
                attention_reason=ATTENTION_NOT_ACCEPTED):
            if flagged_before[receipt.pk] and not not_accepted_track_ids(receipt):
                Receipt.objects.filter(pk=receipt.pk).update(
                    needs_attention=False, attention_reason='', attention_added_by=None,
                    attention_pickup='', attention_at=None)

        if paid_now:
            allocations = []
            for item in ReceiptItem.objects.filter(pk__in=list(moved)).select_related('receipt'):
                due = item_due(item)
                if due > 0:
                    allocations.append((item, due))
            record_payment(allocations, method=ReceiptItemPayment.METHOD_ON_ISSUE,
                           actor=request.user, note=PAID_NOW_NOTE)

    logger.info(
        "mark_items_missing: %d треков → delivered (%s), paid_now=%s, actor=%s",
        len(items), ', '.join(i.track_code.track_code for i in items), paid_now, request.user,
    )
    messages.success(request, _(
        "Посылки возвращены на сортировку: %(count)s. Оплата сохранена за посылками."
    ) % {'count': len(items)})
    return redirect(next_url)
