from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from django.http import HttpResponseForbidden
from django.db.models import Sum, Count, Q, F, DecimalField, Value, CharField, Case, When
from django.db.models.functions import Coalesce, TruncMonth, TruncDate, Concat
from django.utils import timezone
from myprofile.models import Receipt, ReceiptItem, DeliveryHistory
from register.models import PickupPoint
from myprofile.permissions import is_accountant, is_driver, is_staff
from myprofile.receipt_pickup import pickup_q
from django.utils.formats import date_format
from django.utils.translation import gettext as _, get_language


def _has_finance_access(user):
    """Бухгалтер, оператор, водитель или суперпользователь."""
    return (
        is_accountant(user)
        or is_staff(user, include_superuser=False)
        or is_driver(user)
        or (user.is_authenticated and user.is_superuser)
    )


def _is_driver(user):
    """Возвращает True если пользователь — водитель."""
    return is_driver(user)


def _is_accountant_or_staff(user):
    """Возвращает True если пользователь — бухгалтер или оператор."""
    return (
        is_accountant(user)
        or is_staff(user, include_superuser=False)
        or (user.is_authenticated and user.is_superuser)
    )


TOP_CLIENTS_LIMIT = 20

# Трек «отправлен из Китая» — прошёл отметку «Отправлено со склада (Китай)»
_CN_Q = Q(track_code__date_shipped_cn__isnull=False)


def _receipt_aggregates():
    """Стандартный набор агрегатов по чекам (для aggregate/annotate)."""
    return dict(
        total_receipts=Count('id'),
        total_amount=Coalesce(Sum('total_price'), 0, output_field=DecimalField()),
        total_weight=Coalesce(Sum('total_weight'), 0, output_field=DecimalField()),
        paid_count=Count('id', filter=Q(is_paid=True)),
        paid_amount=Coalesce(Sum('total_price', filter=Q(is_paid=True)), 0, output_field=DecimalField()),
        unpaid_count=Count('id', filter=Q(is_paid=False)),
        unpaid_amount=Coalesce(Sum('total_price', filter=Q(is_paid=False)), 0, output_field=DecimalField()),
    )


def _track_aggregates():
    """Агрегаты по позициям чеков: треки всего / из Китая и вес из Китая."""
    return dict(
        total_tracks=Count('id'),
        cn_tracks=Count('id', filter=_CN_Q),
        cn_weight=Coalesce(Sum('weight', filter=_CN_Q), 0, output_field=DecimalField()),
    )


def _items_of(receipt_qs):
    return ReceiptItem.objects.filter(receipt__in=receipt_qs.values('pk'))


def _aggregate_receipts(qs):
    """Агрегирует queryset чеков: суммы, оплачено, вес, треки (в т.ч. из Китая)."""
    agg = qs.aggregate(**_receipt_aggregates())
    agg.update(_items_of(qs).aggregate(**_track_aggregates()))
    return agg


def _grouped_rows(receipt_qs, key, expr=None, item_expr=None, order_by=None):
    """Строки по группе (день/месяц/ПВЗ) с агрегатами чеков и треков.

    key — имя группы в строке; expr/item_expr — выражения группировки для
    чеков и для позиций (None → поле `key` / `receipt__<key>`)."""
    qs = receipt_qs.annotate(**{key: expr}) if expr is not None else receipt_qs
    rows = list(qs.values(key).annotate(**_receipt_aggregates()).order_by(order_by or f'-{key}'))

    items = _items_of(receipt_qs).annotate(_grp=item_expr if item_expr is not None else F(f'receipt__{key}'))
    stats = {r['_grp']: r for r in items.values('_grp').annotate(**_track_aggregates())}
    for row in rows:
        st = stats.get(row[key], {})
        row['total_tracks'] = st.get('total_tracks', 0)
        row['cn_tracks'] = st.get('cn_tracks', 0)
        row['cn_weight'] = st.get('cn_weight', Decimal('0'))
    return rows


def _top_clients(receipt_qs, order_field):
    """Топ клиентов за период по весу или сумме чеков."""
    return list(
        receipt_qs.filter(owner__isnull=False)
        .values('owner_id', 'owner__username', 'owner__first_name', 'owner__last_name')
        .annotate(
            total_receipts=Count('id'),
            total_weight=Coalesce(Sum('total_weight'), 0, output_field=DecimalField()),
            total_amount=Coalesce(Sum('total_price'), 0, output_field=DecimalField()),
        )
        .order_by(f'-{order_field}', 'owner__username')[:TOP_CLIENTS_LIMIT]
    )


def _home_delivery_clients(home_qs):
    """Группирует чеки доставки на дом по клиентам."""
    return list(
        home_qs.annotate(
            client_name=Case(
                When(owner__isnull=False, then=Concat(
                    'owner__username',
                    Value(' ('), 'owner__last_name', Value(' '), 'owner__first_name', Value(')'),
                    output_field=CharField(),
                )),
                default=Value('—'),
                output_field=CharField(),
            ),
        ).values('client_name').annotate(
            total_receipts=Count('id'),
            total_amount=Coalesce(Sum('total_price'), 0, output_field=DecimalField()),
            total_weight=Coalesce(Sum('total_weight'), 0, output_field=DecimalField()),
            paid_amount=Coalesce(Sum('total_price', filter=Q(is_paid=True)), 0, output_field=DecimalField()),
        ).order_by('-total_amount')
    )


_SUM_KEYS = (
    'total_receipts', 'total_amount', 'total_weight', 'paid_count', 'paid_amount',
    'unpaid_count', 'unpaid_amount', 'total_tracks', 'cn_tracks', 'cn_weight',
)


def _sum_rows(rows):
    """Итоговая строка таблицы: сумма числовых колонок."""
    return {k: sum((row.get(k) or 0) for row in rows) for k in _SUM_KEYS}


def _month_label(d):
    """«март 2026» вместо «2026-03» для заголовков; в en месяц с заглавной (March 2026)."""
    label = date_format(d, 'F Y')
    if not (get_language() or '').startswith('en'):
        label = label[:1].lower() + label[1:]
    return label


def _next_month(d):
    return (d.replace(day=28) + timedelta(days=4)).replace(day=1)


# Разумные границы года: мусор в адресе (2026-13, 99999) не должен ронять страницу 500.
_MIN_YEAR, _MAX_YEAR = 2000, 2100


def _parse_year(value, today):
    try:
        year = int(value)
    except (ValueError, TypeError):
        return today.year
    return year if _MIN_YEAR <= year <= _MAX_YEAR else today.year


def _parse_month(value, today):
    """'YYYY-MM' -> (year, month); неверное значение — текущий месяц."""
    try:
        year, month = map(int, value.split('-'))
        date(year, month, 1)
    except (ValueError, TypeError, AttributeError):
        return today.year, today.month
    if not _MIN_YEAR <= year <= _MAX_YEAR:
        return today.year, today.month
    return year, month


@login_required
def finance_summary_view(request):
    """Финансовая сводка по чекам: по дням / месяцам / годам, по ПВЗ, топ клиентов."""
    if not _has_finance_access(request.user):
        return HttpResponseForbidden(_("У вас нет доступа к этой странице."))

    show_accountant = _is_accountant_or_staff(request.user)
    show_driver = _is_driver(request.user)

    # Параметры фильтрации
    today = timezone.localdate()
    view_mode = request.GET.get('mode', 'daily')  # daily | monthly | yearly
    selected_date = request.GET.get('date', str(today))
    selected_month = request.GET.get('month', today.strftime('%Y-%m'))
    selected_year = request.GET.get('year', str(today.year))
    pickup_id = request.GET.get('pickup', '')
    if not pickup_id.isdigit():
        pickup_id = ''  # мусор в параметре не должен ронять страницу и попадать в ссылки

    context = {
        'view_mode': view_mode,
        'selected_date': None,
        'selected_month': selected_month,
        'selected_year': selected_year,
        'selected_pickup': pickup_id,
        'show_accountant': show_accountant,
        'show_driver': show_driver,
    }

    # ── Бухгалтерская часть ──
    if show_accountant:
        # Чеки партнёра Di.Buyer — не выручка ИП (оплату принимает партнёр, сумма 0)
        base_qs = Receipt.objects.filter(source=Receipt.SOURCE_CARGO)
        pickups = PickupPoint.objects.filter(is_active=True, is_home_delivery=False).order_by('id')
        home_pp = PickupPoint.objects.filter(is_home_delivery=True).first()
        if pickup_id:
            try:
                pickup_obj = PickupPoint.objects.get(id=pickup_id)
                base_qs = base_qs.filter(pickup_q(pickup_obj))
            except PickupPoint.DoesNotExist:
                pass

        context['pickups'] = pickups
        context['home_pp'] = home_pp
        context['home_pp_name'] = str(home_pp) if home_pp else ''

        if view_mode == 'yearly':
            year = _parse_year(selected_year, today)
            context['selected_year'] = str(year)
            period_qs = base_qs.filter(created_at__year=year)
            context['period_label'] = str(year)
            # Помесячно внутри года
            context['monthly_rows'] = _grouped_rows(
                period_qs, 'month', expr=TruncMonth('created_at'),
                item_expr=TruncMonth('receipt__created_at'),
            )
            context['monthly_rows_totals'] = _sum_rows(context['monthly_rows'])
            home_period = Q(created_at__year=year)
        elif view_mode == 'monthly':
            year, month = _parse_month(selected_month, today)
            context['selected_month'] = f'{year:04d}-{month:02d}'

            period_qs = base_qs.filter(created_at__year=year, created_at__month=month)
            context['period_label'] = _month_label(date(year, month, 1))
            context['daily_rows'] = _grouped_rows(period_qs, 'created_at')
            context['daily_rows_totals'] = _sum_rows(context['daily_rows'])
            # Последние 12 месяцев
            first_month = date(year, month, 1)
            for _i in range(11):
                first_month = (first_month - timedelta(days=1)).replace(day=1)
            context['monthly_rows'] = _grouped_rows(
                base_qs.filter(created_at__gte=first_month,
                               created_at__lt=_next_month(date(year, month, 1))),
                'month', expr=TruncMonth('created_at'),
                item_expr=TruncMonth('receipt__created_at'),
            )
            home_period = Q(created_at__year=year, created_at__month=month)
        else:
            try:
                sel_date = date.fromisoformat(selected_date)
            except (ValueError, TypeError):
                sel_date = today
            context['selected_date'] = sel_date

            period_qs = base_qs.filter(created_at=sel_date)
            context['period_label'] = sel_date.strftime('%d.%m.%Y')
            last_30 = today - timedelta(days=30)
            context['daily_rows'] = _grouped_rows(base_qs.filter(created_at__gte=last_30), 'created_at')
            context['daily_rows_totals'] = _sum_rows(context['daily_rows'])
            home_period = Q(created_at=sel_date)

        context['totals'] = _aggregate_receipts(period_qs)
        context['by_pickup'] = _grouped_rows(
            period_qs.exclude(pickup_point__isnull=True).exclude(pickup_point=''),
            'pickup_point', order_by='-total_amount',
        )
        context['by_pickup_totals'] = _sum_rows(context['by_pickup'])
        context['top_by_weight'] = _top_clients(period_qs, 'total_weight')
        context['top_by_amount'] = _top_clients(period_qs, 'total_amount')

        # Доставка на дом
        if home_pp and not pickup_id:
            home_qs = Receipt.objects.filter(
                home_period, pickup_q(home_pp), source=Receipt.SOURCE_CARGO,
            )
            context['home_delivery_totals'] = _aggregate_receipts(home_qs)
            context['home_delivery_clients'] = _home_delivery_clients(home_qs)

    # ── Водительская часть ──
    if show_driver:
        driver_ctx = _get_driver_context(request.user, view_mode, selected_date, selected_month, today)
        context.update(driver_ctx)

    # Для не-бухгалтера нужно selected_date из driver context
    if not show_accountant and context['selected_date'] is None:
        try:
            context['selected_date'] = date.fromisoformat(selected_date)
        except (ValueError, TypeError):
            context['selected_date'] = today

    return render(request, 'desktop/finance_summary.html', context)


def _get_driver_context(user, view_mode, selected_date, selected_month, today):
    """Возвращает контекст для водительского блока финансовой сводки."""
    profile = user.userprofile
    delivery_rate = profile.delivery_rate or Decimal('0')

    base_qs = DeliveryHistory.objects.filter(driver=user)
    ctx = {
        'show_driver': True,
        'delivery_rate': delivery_rate,
    }

    if view_mode == 'monthly':
        year, month = _parse_month(selected_month, today)

        period_qs = base_qs.filter(taken_at__year=year, taken_at__month=month)
        groups, driver_totals = _build_driver_groups(period_qs, delivery_rate)

        daily_summary = list(
            period_qs
            .annotate(day=TruncDate('taken_at'))
            .values('day')
            .annotate(
                deliveries=Count('id'),
                weight=Coalesce(Sum('total_weight'), Decimal('0'), output_field=DecimalField()),
            )
            .order_by('-day')
        )
        for row in daily_summary:
            row['earnings'] = (row['weight'] * delivery_rate).quantize(Decimal('1'))

        ctx.update({
            'driver_totals': driver_totals,
            'driver_groups': groups,
            'driver_daily_summary': daily_summary,
        })
    else:
        try:
            sel_date = date.fromisoformat(selected_date)
        except (ValueError, TypeError):
            sel_date = today

        period_qs = base_qs.filter(taken_at__date=sel_date)
        groups, driver_totals = _build_driver_groups(period_qs, delivery_rate)

        last_30 = today - timedelta(days=30)
        daily_summary = list(
            base_qs
            .filter(taken_at__date__gte=last_30)
            .annotate(day=TruncDate('taken_at'))
            .values('day')
            .annotate(
                deliveries=Count('id'),
                weight=Coalesce(Sum('total_weight'), Decimal('0'), output_field=DecimalField()),
            )
            .order_by('-day')
        )
        for row in daily_summary:
            row['earnings'] = (row['weight'] * delivery_rate).quantize(Decimal('1'))

        ctx.update({
            'driver_totals': driver_totals,
            'driver_groups': groups,
            'driver_daily_summary': daily_summary,
        })

    return ctx


def _build_driver_groups(qs, delivery_rate):
    """Группирует доставки по дате+ПВЗ и считает итоги."""
    deliveries = list(
        qs.select_related('pickup_point').prefetch_related('track_codes').order_by('taken_at')
    )

    groups = defaultdict(lambda: {
        'pickup_point': '',
        'date': None,
        'total_weight': Decimal('0'),
        'total_earnings': Decimal('0'),
        'total_tracks': 0,
    })

    grand_weight = Decimal('0')
    grand_earnings = Decimal('0')
    grand_tracks = 0
    total_deliveries = 0

    for d in deliveries:
        d_date = timezone.localdate(d.taken_at)
        pp_name = str(d.pickup_point)
        key = (d_date, pp_name)

        track_count = d.track_codes.count()
        earnings = (d.total_weight * delivery_rate).quantize(Decimal('1'))

        groups[key]['pickup_point'] = pp_name
        groups[key]['date'] = d_date
        groups[key]['total_weight'] += d.total_weight
        groups[key]['total_earnings'] += earnings
        groups[key]['total_tracks'] += track_count

        grand_weight += d.total_weight
        grand_earnings += earnings
        grand_tracks += track_count
        total_deliveries += 1

    # Сортируем по дате (убывание), затем ПВЗ
    sorted_groups = sorted(groups.values(), key=lambda g: (g['date'] or date.min), reverse=True)

    totals = {
        'total_deliveries': total_deliveries,
        'total_weight': grand_weight,
        'total_earnings': grand_earnings,
        'total_tracks': grand_tracks,
    }

    return sorted_groups, totals
