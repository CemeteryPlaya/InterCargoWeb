from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from myprofile.models import Receipt
from decimal import Decimal
from myprofile.receipt_money import amount_due, item_price_for_display, receipt_total
from myprofile.views.utils import get_user_discount, get_global_price_per_kg, create_receipts_for_user
from register.models import UserProfile
from django.utils.translation import gettext as _


@login_required
def delivered_trackcodes_by_date(request):
    RATE = get_global_price_per_kg()
    discount_per_kg = get_user_discount(request.user)
    effective_rate = RATE - discount_per_kg

    receipts = Receipt.objects.filter(owner=request.user).order_by('-created_at')

    # Онлайн-оплата картой (payments): чеки с товарами партнёра Di.Buyer
    # оплачиваются только на ПВЗ.
    partner_receipt_ids = set()
    from payments.providers import any_enabled as card_payment_enabled
    if card_payment_enabled():
        from payments.services import receipts_with_partner_items
        partner_receipt_ids = receipts_with_partner_items(receipts.values_list('id', flat=True))

    # Чеки партнёра Di.Buyer: без суммы, статус — подтвердил ли партнёр оплату
    from myprofile.partner_receipts import unpaid_partner_receipts
    partner_unpaid = {r.id for r in unpaid_partner_receipts(list(receipts))}

    from payments.services import ONLINE_PAYABLE_STATUSES
    for receipt in receipts:
        receipt.has_partner_items = receipt.id in partner_receipt_ids
        receipt.is_partner = receipt.source == Receipt.SOURCE_DIBUYER
        receipt.partner_paid = receipt.is_partner and receipt.id not in partner_unpaid
        receipt.display_pickup_point = receipt.pickup_point or ''
        receipt.items_list = list(receipt.items.select_related('track_code').all())

        # Определяем цену за кг для этого чека
        if receipt.price_per_kg > 0:
            receipt_rate = receipt.price_per_kg
        else:
            if receipt.total_weight > 0:
                receipt_rate = receipt.total_price / receipt.total_weight
            else:
                receipt_rate = effective_rate

        # Цена позиции — из сохранённого item_price (единый источник, receipt_money);
        # тариф receipt_rate нужен только для показа у позиций без item_rate.
        computed_weight = Decimal("0")
        for item in receipt.items_list:
            weight = item.display_weight or Decimal("0")
            item.price = item_price_for_display(item)
            item.rate = item.item_rate or receipt_rate
            computed_weight += weight

        receipt.computed_weight = computed_weight
        receipt.computed_price = receipt_total(receipt)
        # Онлайн-оплата: «К оплате» — остаток по позициям; кнопка — только когда
        # чек ушёл в доставку, в pending — подсказка (payments.card_payment_blocker).
        receipt.amount_due = amount_due(receipt)
        receipt.online_payable = receipt.status in ONLINE_PAYABLE_STATUSES
        receipt.awaiting_dispatch = receipt.status == 'pending'

    # Ссылка на оплату из ПВЗ пользователя
    payment_link = None
    try:
        if request.user.userprofile.pickup and request.user.userprofile.pickup.payment_link:
            payment_link = request.user.userprofile.pickup.payment_link
    except UserProfile.DoesNotExist:
        pass

    return render(request, 'desktop/delivered_posts.html', {
        'receipts': receipts,
        'payment_link': payment_link,
    })


@login_required
def generate_daily_receipt(request):
    receipt = create_receipts_for_user(request.user, statuses=('delivered', 'shipping_pp', 'ready'))
    if not receipt:
        messages.info(request, _("Нет новых доставленных посылок для формирования чека."))
        return redirect('delivered_posts')

    messages.success(request, f"Создан чек #{receipt.id} на сумму {receipt.total_price} тг.")
    return redirect('delivered_posts')


@login_required
def receipt_list(request):
    # Канонический список чеков клиента рендерит delivered_trackcodes_by_date
    # ('delivered_posts') — там считаются computed_weight/price и есть шаблон.
    # Этот URL ('/profile/receipts/') сохранён для старых ссылок и редиректит туда.
    return redirect('delivered_posts')


@require_POST
@login_required
def pay_receipt(request, receipt_id):
    # Онлайн-оплата — в приложении payments (Halyk ePay); здесь только проверка владельца.
    get_object_or_404(Receipt, id=receipt_id, owner=request.user)
    # PAYMENT COMMENTED OUT: оплата отключена
    # if not receipt.is_paid:
    #     receipt.is_paid = True
    #     receipt.paid_at = parse_paid_at(request)
    #     receipt.save()
    return redirect('delivered_posts')


@login_required
def print_receipt(request, receipt_id):
    """Печатная форма чека (HTML → PDF через диалог печати браузера).
    Формат страницы Letter, шрифт x2 для удобства чтения."""
    receipt = get_object_or_404(Receipt, id=receipt_id, owner=request.user)

    # Read-only валидация чека перед печатью (журналирует нарушения, не блокирует)
    from myprofile.execution_validator.receipt_contracts import validate_receipt_readonly
    validate_receipt_readonly(receipt, function_name='print_receipt')

    RATE = get_global_price_per_kg()
    discount_per_kg = get_user_discount(request.user)
    effective_rate = RATE - discount_per_kg

    # Определяем фактический тариф чека
    if receipt.price_per_kg > 0:
        receipt_rate = receipt.price_per_kg
    elif receipt.total_weight > 0:
        receipt_rate = receipt.total_price / receipt.total_weight
    else:
        receipt_rate = effective_rate

    items = []
    computed_weight = Decimal("0")
    total_price = Decimal("0")
    for item in receipt.items.select_related('track_code').all():
        weight = item.display_weight or Decimal("0")
        price = item_price_for_display(item)
        items.append({
            'track_code': item.display_track_code,
            'weight': weight,
            'price': price,
            'rate': item.item_rate or receipt_rate,
        })
        computed_weight += weight
        total_price += price

    # Имя клиента и ПВЗ
    full_name = request.user.get_full_name()
    owner_name = f"{request.user.username}" + (f" ({full_name})" if full_name else "")

    pickup_name = receipt.pickup_point or ''
    if not pickup_name:
        try:
            if request.user.userprofile.pickup:
                pickup_name = str(request.user.userprofile.pickup)
        except UserProfile.DoesNotExist:
            pass

    return render(request, 'shared/print/receipt_print.html', {
        'receipt': receipt,
        'items': items,
        'total_weight': computed_weight,
        'total_price': total_price,
        'owner_name': owner_name,
        'pickup_name': pickup_name,
        'rate': receipt_rate,
    })
