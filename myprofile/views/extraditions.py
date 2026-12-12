import logging

from django.contrib.auth.decorators import login_required
from django.shortcuts import render, redirect
from django.contrib import messages
from django.db import connection, transaction
from django.http import JsonResponse, HttpResponseForbidden
from django.views.decorators.http import require_POST
from decimal import Decimal
from myprofile.receipt_money import (
    amount_due, item_due, item_paid, item_price_for_display, overpaid_by_route, paid_by_method,
    receipt_total,
)
from myprofile.views.missing_items import (
    can_mark_missing, item_in_operator_scope, operator_pickup_ids,
)
from myprofile.models import (
    Extradition, ExtraditionPackage, ExtraditionSession, ReceiptItemPayment, StorageCell, TrackCode,
)
from myprofile.scan_utils import find_by_scan, normalize_scan_code
from myprofile.views.utils import notify_receipt_claimed_telegram, notify_in_user_language
from myprofile.receipt_lifecycle import (
    ReceiptLifecycleError, force_issue, issue_to_client as lifecycle_issue,
)
from myprofile.partner_receipts import partner_issue_error
from register.models import UserProfile, PickupPoint
from django.utils.translation import gettext as _

logger = logging.getLogger(__name__)


# Уникальный ключ для pg_advisory_xact_lock, сериализующий генерацию FST-PKG-*.
_FST_PKG_BARCODE_LOCK_KEY = 0x46535450  # 'FSTP'


def _next_fst_pkg_barcode():
    """Генерирует следующий штрихкод вида FST-PKG-000000001 (автоинкремент, 9 цифр).

    Защищено pg_advisory_xact_lock: вызывать ТОЛЬКО внутри transaction.atomic(),
    чтобы параллельные запросы не получили один и тот же номер.
    """
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [_FST_PKG_BARCODE_LOCK_KEY])
    last = (
        ExtraditionPackage.objects
        .filter(barcode__startswith='FST-PKG-')
        .order_by('-barcode')
        .values_list('barcode', flat=True)
        .first()
    )
    if last:
        try:
            num = int(last[8:]) + 1  # 'FST-PKG-' = 8 символов
        except (ValueError, IndexError):
            num = 1
    else:
        num = 1
    return f"FST-PKG-{num:09d}"


def _can_issue(user):
    """Проверяет, может ли пользователь выдавать посылки (superuser, is_staff или is_pp_worker)."""
    if user.is_superuser:
        return True
    try:
        profile = user.userprofile
        return profile.is_staff or profile.is_pp_worker
    except UserProfile.DoesNotExist:
        return False


@login_required
def extradition_view(request):
    """
    Оформление выдачи по штрихкоду пакета.
    Проверяем оплату всех чеков, создаём Extradition и меняем статусы треков.
    """
    if not _can_issue(request.user):
        return HttpResponseForbidden(_("У вас нет доступа к этой странице."))

    if request.method == 'POST':
        barcode = request.POST.get('barcode', '').strip()
        comment = request.POST.get('comment', '').strip()

        if not barcode:
            messages.error(request, _("Введите штрихкод пакета."))
            return redirect('extradition')

        package = find_by_scan(ExtraditionPackage.objects.all(), 'barcode', barcode)
        if package is None:
            messages.error(request, f"Пакет с штрихкодом '{normalize_scan_code(barcode)}' не найден.")
            return redirect('extradition')
        barcode = package.barcode

        if package.is_issued:
            messages.warning(request, f"Пакет '{barcode}' уже был выдан.")
            return redirect('extradition')

        all_receipts = package.receipts.all()
        if not all_receipts.exists():
            messages.error(request, f"В пакете '{barcode}' нет чеков.")
            return redirect('extradition')

        # Посылки Di.Buyer — только после отметки партнёра об оплате (оплату
        # принимает партнёр, не ПВЗ): myprofile/partner_receipts.py
        partner_error = partner_issue_error(list(all_receipts))
        if partner_error:
            messages.error(request, partner_error)
            return redirect('extradition')

        # PAYMENT COMMENTED OUT: проверка оплаты убрана
        # unpaid = all_receipts.filter(is_paid=False)
        # if unpaid.exists():
        #     messages.error(request, f"Пакет '{barcode}' НЕ ОПЛАЧЕН! Выдача запрещена.")
        #     return redirect('extradition')

        with transaction.atomic():
            # Re-fetch with lock to prevent double-submit race condition
            package = ExtraditionPackage.objects.select_for_update().get(id=package.id)
            if package.is_issued:
                messages.warning(request, f"Пакет '{barcode}' уже был выдан.")
                return redirect('extradition')
            if Extradition.objects.filter(package=package).exists():
                # Выдача уже оформлена, а флаг пакета не выставлен — чиним флаг,
                # повторную выдачу не создаём (иначе IntegrityError package_id)
                package.is_issued = True
                package.save(update_fields=['is_issued'])
                messages.warning(request, f"Пакет '{barcode}' уже был выдан.")
                return redirect('extradition')

            extradition = Extradition.objects.create(
                package=package,
                user=package.user,
                issued_by=request.user,
                pickup_point=package.pickup_point_display,
                comment=comment,
                confirmed=True
            )

            # Lifecycle: accepted_pvz/delivered_pvz → claimed. Переплату (кроме
            # картой с расхождением — её возвращает банк) оператор этого экрана
            # видит как «Вернуть клиенту» и возвращает наличными.
            receipt_list = list(all_receipts)
            try:
                lifecycle_issue(receipt_list, request.user, refund_overpaid=True)
            except ReceiptLifecycleError as e:
                logger.warning("extradition lifecycle: %s", e)
                force_issue(receipt_list, request.user, refund_overpaid=True)

            # Меняем статус всех трек-кодов через чеки
            issued_count = 0
            for receipt in all_receipts:
                for item in receipt.items.all():
                    track = item.track_code
                    if track is None:
                        continue
                    track.status = 'claimed'
                    track.set_status_date()
                    track.log_status_change(request.user)
                    track.save()
                    issued_count += 1

            # Одно уведомление на клиента вместо per-track
            if issued_count and package.user:
                _cnt, _pp, _bc = issued_count, extradition.pickup_point, package.barcode
                notify_in_user_language(package.user, lambda: _(
                    "📦 Выдано посылок: %(count)s. Пункт: %(pickup_point)s. "
                    "Штрих-код выдачи: %(barcode)s") % {
                    'count': _cnt, 'pickup_point': _pp, 'barcode': _bc,
                })

            # Telegram-уведомления по чекам (вместо per-track)
            for receipt in all_receipts:
                receipt.refresh_from_db()
                notify_receipt_claimed_telegram(receipt, pickup_label=extradition.pickup_point)

            # Удаляем ячейку хранения клиента (если есть)
            try:
                user_pickup = package.user.userprofile.pickup
                if user_pickup:
                    StorageCell.objects.filter(
                        pickup_point=user_pickup, user=package.user
                    ).delete()
            except (UserProfile.DoesNotExist, AttributeError):
                pass

            package.is_issued = True
            package.save()

            # Закрываем сессию выдачи
            ExtraditionSession.objects.filter(package=package).delete()

        messages.success(request, f"✅ Выдача пакета '{barcode}' оформлена успешно.")
        return redirect('extradition')

    # Для superuser — список всех ПВЗ для выбора
    context = {}
    if request.user.is_superuser:
        context['all_pickups'] = PickupPoint.objects.filter(is_active=True).order_by('id')

    # Открытые сессии выдачи для этого ПВЗ
    try:
        worker_pickup = request.user.userprofile.pickup if not request.user.is_superuser else None
    except (UserProfile.DoesNotExist, AttributeError):
        worker_pickup = None

    try:
        sessions_qs = ExtraditionSession.objects.select_related(
            'package__user', 'opened_by', 'pickup_point'
        ).order_by('-opened_at')
        if worker_pickup:
            sessions_qs = sessions_qs.filter(pickup_point=worker_pickup)
        context['sessions'] = list(sessions_qs)
    except Exception:
        context['sessions'] = []

    return render(request, "desktop/extraditions.html", context)


@login_required
def search_package(request):
    """
    AJAX: Поиск пакета по штрихкоду.
    Возвращает данные о пакете с чеками, сгруппированными по Receipt.
    """
    if not _can_issue(request.user):
        return JsonResponse({'error': _('Нет доступа')}, status=403)

    barcode = request.GET.get('barcode', '').strip()
    if not barcode:
        return JsonResponse({'error': _('Введите штрихкод')}, status=400)

    try:
        package = find_by_scan(ExtraditionPackage.objects.all(), 'barcode', barcode)
        if package is None:
            raise ExtraditionPackage.DoesNotExist

        receipts = package.receipts.prefetch_related('items__track_code').all()
        # «Посылки нет» перед выдачей — только для посылок на ПВЗ невыданного пакета
        allow_missing = not package.is_issued and can_mark_missing(request.user)
        operator_pickups = operator_pickup_ids(request.user) if allow_missing else set()

        receipts_data = []
        all_paid = True
        package_due = 0
        package_refund = 0

        for receipt in receipts:
            items = receipt.items.all()
            tracks_data = []
            computed_weight = Decimal("0")
            for item in items:
                track = item.track_code
                weight = item.display_weight or Decimal("0")
                computed_weight += weight

                missing_ok = (allow_missing and track is not None and track.status == 'ready'
                              and track.owner_id is not None
                              and receipt.status in ('delivered_pvz', 'accepted_pvz')
                              and item_in_operator_scope(request.user, item, operator_pickups))
                tracks_data.append({
                    'track_code': item.display_track_code,
                    'track_id': track.id if missing_ok else None,
                    'description': (track.description if track else '') or '',
                    'weight': float(weight),
                    'price': int(item_price_for_display(item)),
                    'due': int(item_due(item)),
                    'paid': int(item_paid(item)),  # «Оплачено ранее» у позиции
                })

            computed_price = int(receipt_total(receipt))
            # К оплате / вернуть клиенту при выдаче (оплаты по позициям).
            # Переплату картой из платежа с расхождением возвращает банк — она не
            # входит во «Вернуть клиенту» (наличные), показывается отдельной пометкой.
            due = int(amount_due(receipt))
            cash_refund, bank_refund = overpaid_by_route(receipt)
            refund = int(cash_refund)
            package_due += due
            package_refund += refund

            # PAYMENT COMMENTED OUT: is_paid check removed
            # if not receipt.is_paid:
            #     all_paid = False

            receipts_data.append({
                'receipt_id': receipt.id,
                'receipt_number': receipt.receipt_number,
                'created_at': receipt.created_at.strftime('%d.%m.%Y') if receipt.created_at else '',
                # PAYMENT COMMENTED OUT
                # 'is_paid': receipt.is_paid,
                # 'paid_at': receipt.paid_at.strftime('%d.%m.%Y %H:%M') if receipt.paid_at else None,
                'total_weight': float(computed_weight),
                'total_price': computed_price,
                'paid_card': int(paid_by_method(receipt, ReceiptItemPayment.METHOD_CARD)),
                'due': due,
                'refund': refund,
                'bank_refund': int(bank_refund),
                'tracks': tracks_data,
            })

        package_total = sum(r['total_price'] for r in receipts_data)

        # Ячейка хранения клиента
        cell_display = None
        try:
            user_pickup = package.user.userprofile.pickup
            if user_pickup:
                cell = StorageCell.objects.filter(
                    pickup_point=user_pickup, user=package.user
                ).first()
                if cell:
                    cell_display = cell.display_number
                elif TrackCode.objects.filter(
                    owner=package.user, status='ready',
                ).exists():
                    cell_display = 'Доставлено на ПВЗ'
        except (UserProfile.DoesNotExist, AttributeError):
            pass

        # Открываем / обновляем сессию выдачи (только для невыданных пакетов)
        if not package.is_issued:
            try:
                session_pickup = package.user.userprofile.pickup
            except (UserProfile.DoesNotExist, AttributeError):
                session_pickup = None
            try:
                ExtraditionSession.objects.update_or_create(
                    package=package,
                    defaults={
                        'pickup_point': session_pickup,
                        'opened_by': request.user,
                    },
                )
            except Exception as e:
                logger.warning("Не удалось создать сессию выдачи: %s", e)

        return JsonResponse({
            'found': True,
            'barcode': package.barcode,
            'owner': package.user.username,
            'owner_full_name': package.user.get_full_name() or '',
            'pickup_point': package.pickup_point_display,
            'cell_number': cell_display,
            # PAYMENT COMMENTED OUT: 'is_paid': all_paid,
            'is_issued': package.is_issued,
            'receipts': receipts_data,
            'package_total': package_total,
            'package_due': package_due,
            'package_refund': package_refund,
        })

    except ExtraditionPackage.DoesNotExist:
        return JsonResponse({'found': False, 'error': 'Пакет не найден'}, status=404)


@login_required
def get_sessions(request):
    """AJAX: Возвращает список открытых сессий выдачи для ПВЗ сотрудника."""
    if not _can_issue(request.user):
        return JsonResponse({'error': _('Нет доступа')}, status=403)

    try:
        worker_pickup = request.user.userprofile.pickup if not request.user.is_superuser else None
    except (UserProfile.DoesNotExist, AttributeError):
        worker_pickup = None

    try:
        sessions_qs = ExtraditionSession.objects.select_related(
            'package__user', 'opened_by'
        ).order_by('-opened_at')
        if worker_pickup:
            sessions_qs = sessions_qs.filter(pickup_point=worker_pickup)

        result = []
        for s in sessions_qs:
            pkg = s.package
            receipt_count = pkg.receipts.count()
            result.append({
                'session_id': s.id,
                'barcode': pkg.barcode,
                'owner': pkg.user.username,
                'owner_full_name': pkg.user.get_full_name() or '',
                'receipt_count': receipt_count,
                'opened_by': s.opened_by.username if s.opened_by else '',
                'opened_at': s.opened_at.strftime('%H:%M'),
            })
    except Exception as e:
        logger.warning("Ошибка загрузки сессий: %s", e)
        result = []

    return JsonResponse({'sessions': result})


@login_required
@require_POST
def close_session(request):
    """AJAX: Закрывает (удаляет) сессию выдачи без оформления выдачи."""
    if not _can_issue(request.user):
        return JsonResponse({'error': _('Нет доступа')}, status=403)

    session_id = request.POST.get('session_id')
    if not session_id:
        return JsonResponse({'error': _('Не указан ID сессии')}, status=400)

    try:
        ExtraditionSession.objects.filter(id=session_id).delete()
    except Exception as e:
        logger.warning("Ошибка закрытия сессии %s: %s", session_id, e)
    return JsonResponse({'success': True})


# PAYMENT COMMENTED OUT: toggle_payment view disabled
@login_required
@require_POST
def toggle_payment(request):
    return JsonResponse({'error': _('Оплата временно отключена')}, status=403)


@login_required
def warehouse_get_receipts(request):
    """
    AJAX GET: возвращает список невыданных чеков клиента для быстрой выдачи со Склада ПВЗ.
    """
    if not _can_issue(request.user):
        return JsonResponse({'error': _('Нет доступа')}, status=403)

    user_id = request.GET.get('user_id')
    if not user_id:
        return JsonResponse({'error': _('Не указан клиент')}, status=400)

    from django.contrib.auth.models import User
    from myprofile.models import Receipt
    try:
        owner = User.objects.get(id=user_id)
    except User.DoesNotExist:
        return JsonResponse({'error': _('Клиент не найден')}, status=404)

    receipts = (
        Receipt.objects
        .filter(owner=owner, is_claimed=False)
        .prefetch_related('items__track_code')
        .order_by('created_at')
    )

    receipts_data = []
    for receipt in receipts:
        items = receipt.items.all()
        tracks_data = []
        computed_weight = Decimal("0")

        for item in items:
            track = item.track_code
            weight = item.display_weight or Decimal("0")
            computed_weight += weight
            tracks_data.append({
                'track_code': item.display_track_code,
                'weight': float(weight),
                'status': track.status if track else '',
            })

        computed_price = int(receipt_total(receipt))

        # Проверяем, входит ли чек в пакет выдачи
        packages = list(receipt.extradition_packages.filter(is_issued=False).values('id', 'barcode'))

        receipts_data.append({
            'receipt_id': receipt.id,
            'receipt_number': receipt.receipt_number,
            'created_at': receipt.created_at.strftime('%d.%m.%Y') if receipt.created_at else '',
            'total_weight': float(computed_weight),
            'total_price': computed_price,
            # Расчёт при выдаче: оплачено картой и остаток к оплате (оплаты по позициям)
            'paid_card': int(paid_by_method(receipt, ReceiptItemPayment.METHOD_CARD)),
            'due': int(amount_due(receipt)),
            'tracks': tracks_data,
            'in_packages': packages,
        })

    return JsonResponse({
        'owner': owner.username,
        'owner_full_name': owner.get_full_name() or '',
        'receipts': receipts_data,
    })


@login_required
@require_POST
def warehouse_quick_issue_receipt(request):
    """
    AJAX POST: быстрая выдача одного чека со Склада ПВЗ.
    Удаляет чек из пакета выдачи (если он там есть), оформляет выдачу,
    помечает чек и треки как выданные.
    """
    if not _can_issue(request.user):
        return JsonResponse({'error': _('Нет доступа')}, status=403)

    from myprofile.models import Receipt
    receipt_id = request.POST.get('receipt_id', '').strip()
    if not receipt_id:
        return JsonResponse({'error': _('Не указан ID чека')}, status=400)

    try:
        receipt = Receipt.objects.prefetch_related('items__track_code', 'extradition_packages').get(id=receipt_id)
    except Receipt.DoesNotExist:
        return JsonResponse({'error': _('Чек не найден')}, status=404)

    if receipt.is_claimed:
        return JsonResponse({'error': _('Чек уже выдан')}, status=400)

    partner_error = partner_issue_error([receipt])
    if partner_error:
        return JsonResponse({'error': partner_error}, status=400)

    PICKUP_LABEL = "Быстрая выдача со Склад ПВЗ"

    with transaction.atomic():
        # Двойное нажатие: повторная проверка под блокировкой строки чека
        if Receipt.objects.select_for_update().filter(id=receipt.id, is_claimed=True).exists():
            return JsonResponse({'error': _('Чек уже выдан')}, status=400)

        # Убираем чек из всех невыданных пакетов
        for pkg in receipt.extradition_packages.filter(is_issued=False):
            pkg.receipts.remove(receipt)
            # Если пакет стал пустым — помечаем как выданный
            if not pkg.receipts.exists():
                pkg.is_issued = True
                pkg.save(update_fields=['is_issued'])
                ExtraditionSession.objects.filter(package=pkg).delete()

        # Создаём пакет быстрой выдачи с уникальным штрихкодом FST-PKG-XXXXXXXXX
        fst_barcode = _next_fst_pkg_barcode()
        temp_pkg = ExtraditionPackage.objects.create(
            user=receipt.owner,
            barcode=fst_barcode,
            comment=PICKUP_LABEL,
            is_issued=True,
        )
        temp_pkg.receipts.add(receipt)

        Extradition.objects.create(
            package=temp_pkg,
            user=receipt.owner,
            issued_by=request.user,
            pickup_point=PICKUP_LABEL,
            comment=PICKUP_LABEL,
            confirmed=True,
        )

        # Lifecycle: → claimed
        try:
            lifecycle_issue([receipt], request.user)
        except ReceiptLifecycleError as e:
            logger.warning("quick_issue lifecycle: %s", e)
            force_issue([receipt], request.user)
        receipt.refresh_from_db()
        notify_receipt_claimed_telegram(receipt, pickup_label=PICKUP_LABEL)

        # Меняем статус треков
        track_codes_issued = []
        for item in receipt.items.all():
            track = item.track_code
            if not track:
                continue
            track.status = 'claimed'
            track.set_status_date()
            track.log_status_change(request.user)
            track.save()
            track_codes_issued.append(track.track_code)

        # Одно уведомление на клиента вместо per-track
        if track_codes_issued and receipt.owner:
            _cnt, _pl = len(track_codes_issued), PICKUP_LABEL
            notify_in_user_language(receipt.owner, lambda: _(
                "📦 Выдано посылок: %(count)s (%(pickup_label)s).") % {
                'count': _cnt, 'pickup_label': _pl,
            })

    return JsonResponse({
        'success': True,
        'receipt_id': receipt.id,
        'receipt_number': receipt.receipt_number,
        'tracks_issued': track_codes_issued,
    })

# @login_required
# @require_POST
# def toggle_payment(request):
#     """
#     AJAX: Переключение статуса оплаты для одного чека.
#     Принимает receipt_id, переключает is_paid.
#     """
#     if not _can_issue(request.user):
#         return JsonResponse({'error': _('Нет доступа')}, status=403)
#     receipt_id = request.POST.get('receipt_id', '').strip()
#     if not receipt_id:
#         return JsonResponse({'error': _('Не указан ID чека')}, status=400)
#     try:
#         receipt = Receipt.objects.get(id=receipt_id)
#         receipt.is_paid = not receipt.is_paid
#         if receipt.is_paid:
#             receipt.paid_at = parse_paid_at(request)
#         else:
#             receipt.paid_at = None
#         receipt.save()
#         return JsonResponse({
#             'success': True, 'receipt_id': receipt.id,
#             'is_paid': receipt.is_paid,
#             'paid_at': receipt.paid_at.strftime('%d.%m.%Y %H:%M') if receipt.paid_at else None,
#         })
#     except Receipt.DoesNotExist:
#         return JsonResponse({'error': _('Чек не найден')}, status=404)
#     except Exception as e:
#         return JsonResponse({'error': str(e)}, status=500)
