"""Исправление исторических сумм чеков под оплату по позициям (спека §5.8).

Без флагов — отчёт (dry-run, только чтение). С ``--fix`` — исправление; каждый
чек (и каждый онлайн-платёж) — в своей транзакции: ошибка попадает в отчёт,
команда идёт дальше. Повторный ``--fix`` ничего не меняет.

Разделы (порядок важен: оплаты пишутся по окончательным ценам позиций):
  1. Позиции без цены (item_price = item_rate = 0, вес > 0, чек Inter Cargo,
     трек без rate_override) — тариф из price_per_kg чека, иначе
     total_price / total_weight; цены делят сумму чека по весу (Σ == total_price).
  2. total_price ≠ Σ item_price — в отчёт «вручную»; чеки из ``--set-total``
     приводятся к заданной сумме (делится по весу, тариф = сумма / вес).
  3. is_paid=True без записей оплат — оплаты method='legacy' на остаток каждой
     позиции (paid_at чека не меняется).
  4. Оплаченные EpayPayment без раскладки — оплаты method='card' по снимку
     allocation (или по позициям чека, если снимка нет); только если у чека
     ещё нет оплат, иначе (и при любом расхождении) — в отчёт.

Запуск:  python manage.py audit_receipt_amounts
         python manage.py audit_receipt_amounts --fix --set-total IC-033355=58310
"""
import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import DecimalField, F, Q, Sum, Value
from django.db.models.functions import Coalesce

from myprofile.models import Receipt, ReceiptItem, ReceiptItemPayment
from myprofile.receipt_money import ZERO, item_due, receipt_total, record_payment, split_amount_by_weight
from myprofile.signals import _recalc_receipt_safe
from payments.models import EpayPayment
from payments.services import _allocation_items

LEGACY_NOTE = 'Миграция данных'
CENT = Decimal('0.01')


class _Skip(Exception):
    """Чек/платёж нельзя исправить автоматически — в отчёт «вручную»."""


class _Unsettled(_Skip):
    """Оплаченный чек, сумма которого не сходится с позициями: legacy-оплаты
    не пишутся (записали бы деньги, которых клиент не платил) — решить до выката."""


def _rate(value):
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def _parse_set_total(raw):
    number, sep, amount = (raw or '').partition('=')
    number = number.strip()
    try:
        amount = Decimal(amount.strip())
    except InvalidOperation:
        amount = None
    if not sep or not number or amount is None or amount <= 0 or amount != amount.to_integral_value():
        raise CommandError(f"--set-total: ожидается НОМЕР=СУММА в целых ₸, получено {raw!r}")
    return number, amount


def _parse_since(raw):
    try:
        return datetime.date.fromisoformat(raw)
    except ValueError:
        raise CommandError(f"--since: ожидается дата ГГГГ-ММ-ДД, получено {raw!r}")


class Command(BaseCommand):
    help = ("Исправление исторических сумм чеков (позиции без цены, ручные суммы, "
            "старые отметки оплаты, онлайн-платежи без раскладки). Без --fix — только отчёт.")

    def add_arguments(self, parser):
        parser.add_argument('--fix', action='store_true',
                            help='Применить исправления (иначе только отчёт, данные не меняются).')
        parser.add_argument('--since', type=_parse_since, default=None,
                            help='Только чеки/платежи, созданные с этой даты (ГГГГ-ММ-ДД).')
        parser.add_argument('--set-total', action='append', default=[], metavar='НОМЕР=СУММА',
                            help='Привести чек к сумме (делится по весу позиций), напр. IC-033355=58310.')

    # ── вход ────────────────────────────────────────────────────────────────
    def handle(self, *args, **options):
        self.fix = options['fix']
        self.since = options['since']
        self.set_totals = dict(_parse_set_total(raw) for raw in options['set_total'])
        self.verbose = options['verbosity'] >= 2
        # dry-run: какие цены позиций станут после разделов 1–2 и какие чеки
        # получат оплаты в разделе 3 — чтобы прогноз разделов 3–4 совпал с --fix.
        self.planned_prices = {}
        self.planned_totals = {}
        self.planned_legacy = set()
        self.changed = 0
        self.stats = {}

        mode = '--fix' if self.fix else 'dry-run'
        self.stdout.write(f"[{mode}] Аудит сумм чеков"
                          + (f" с {self.since:%Y-%m-%d}" if self.since else ''))

        handled = self._section_zero_prices()
        self._section_totals(handled)
        self._section_legacy_paid()
        self._section_epay()
        self._summary(mode)

    def _receipts(self):
        qs = Receipt.objects.filter(source=Receipt.SOURCE_CARGO)
        if self.since:
            qs = qs.filter(created_at__gte=self.since)
        return qs

    def _price(self, item):
        return self.planned_prices.get(item.pk, item.item_price or ZERO)

    def _manual(self, section, label, exc):
        self.stats[section]['manual'] += 1
        if isinstance(exc, _Unsettled):
            self.stats[section]['unsettled'] += 1
        self.stdout.write(f"  [вручную] {label}: {exc}")

    def _error(self, section, label, exc):
        self.stats[section]['errors'] += 1
        self.stdout.write(f"  [ошибка] {label}: {exc}")

    def _try_plan(self, section, label, plan):
        """(True, план) или (False, None): _Skip — «вручную», любая другая
        ошибка — «ошибка»; один кривой чек не прерывает прогон (и dry-run)."""
        try:
            return True, plan()
        except _Skip as exc:
            self._manual(section, label, exc)
        except Exception as exc:  # noqa: BLE001
            self._error(section, label, exc)
        return False, None

    def _run_atomic(self, section, label, func):
        """Исправление одного чека/платежа; ошибка — в отчёт, команда продолжает."""
        try:
            with transaction.atomic():
                written = func()
        except _Skip as exc:
            self._manual(section, label, exc)
            return False
        except Exception as exc:  # noqa: BLE001 — один чек не должен останавливать всю миграцию
            self._error(section, label, exc)
            return False
        self.changed += written or 0   # только после фиксации транзакции
        return True

    def _new_stats(self, section):
        self.stats[section] = {'found': 0, 'fixed': 0, 'manual': 0, 'errors': 0, 'unsettled': 0}
        return self.stats[section]

    def _apply_prices(self, receipt, new_prices, new_rate):
        """Записывает цены позиций и пересчитывает чек (в т.ч. финализированный)."""
        for item, price in new_prices:
            item.item_price = price
            item.item_rate = new_rate
            item.save(update_fields=['item_price', 'item_rate'])
        receipt.refresh_from_db()
        # is_paid не пересчитываем: старая отметка без записей оплат нужна разделу 3
        _recalc_receipt_safe(receipt, refresh_paid=False)
        return len(new_prices)

    def _print_prices(self, new_prices, new_rate):
        for item, price in new_prices:
            self.stdout.write(
                f"      {item.display_track_code or item.pk}: {item.weight} кг, "
                f"{item.item_price} ₸ ({item.item_rate} ₸/кг) → {price} ₸ ({new_rate} ₸/кг)")

    # ── 1. Позиции без цены ─────────────────────────────────────────────────
    def _section_zero_prices(self):
        self.stdout.write("\n1. Позиции без цены (item_price = 0, item_rate = 0, вес > 0)")
        stats = self._new_stats('zero')
        items = (ReceiptItem.objects
                 .filter(receipt__in=self._receipts(), item_price=0, item_rate=0, weight__gt=0)
                 .filter(Q(track_code__isnull=True) | Q(track_code__rate_override__isnull=True))
                 .exclude(receipt__receipt_number__in=list(self.set_totals)))
        receipt_ids = sorted(set(items.values_list('receipt_id', flat=True)))
        for receipt in Receipt.objects.filter(pk__in=receipt_ids).order_by('id'):
            stats['found'] += 1
            label = f"чек {receipt.receipt_number}"
            ok, plan = self._try_plan('zero', label, lambda r=receipt: self._plan_zero_prices(r))
            if not ok:
                continue
            new_prices, rate = plan
            self.stdout.write(f"  {label}: тариф {rate} ₸/кг, сумма чека {receipt.total_price} ₸")
            self._print_prices(new_prices, rate)
            if not self.fix:
                self.planned_prices.update((item.pk, price) for item, price in new_prices)
                continue

            def apply(receipt=receipt):
                locked = Receipt.objects.select_for_update().get(pk=receipt.pk)
                fresh_prices, fresh_rate = self._plan_zero_prices(locked)
                return self._apply_prices(locked, fresh_prices, fresh_rate)

            if self._run_atomic('zero', label, apply):
                stats['fixed'] += 1
        return set(receipt_ids)

    def _plan_zero_prices(self, receipt):
        all_items = list(receipt.items.select_related('track_code').order_by('id'))
        zero = [i for i in all_items
                if not i.item_price and not i.item_rate and (i.weight or ZERO) > 0
                and (i.track_code is None or i.track_code.rate_override is None)]
        if not zero:
            raise _Skip('позиций без цены уже нет')
        if ReceiptItemPayment.objects.filter(item__in=zero).exists():
            raise _Skip('по позициям без цены есть оплаты')
        if receipt.price_per_kg and receipt.price_per_kg > 0:
            rate = _rate(receipt.price_per_kg)
        elif receipt.total_price > 0 and receipt.total_weight > 0:
            rate = _rate(receipt.total_price / receipt.total_weight)
        else:
            raise _Skip('нет ни тарифа чека, ни суммы — цену восстановить не из чего')
        zero_ids = {i.pk for i in zero}
        rest = sum(((i.item_price or ZERO) for i in all_items if i.pk not in zero_ids), ZERO)
        remainder = receipt.total_price - rest
        if remainder <= 0:
            raise _Skip(f'сумма чека {receipt.total_price} ₸ не покрывает позиции без цены '
                        f'(остальные позиции — {rest} ₸)')
        parts = split_amount_by_weight(remainder, [i.weight for i in zero])
        return list(zip(zero, parts)), rate

    # ── 2. Сумма чека ≠ Σ позиций ──────────────────────────────────────────
    def _section_totals(self, zero_receipt_ids):
        self.stdout.write("\n2. Сумма чека ≠ Σ цен позиций")
        stats = self._new_stats('totals')
        for number, amount in self.set_totals.items():
            self._set_total(number, amount)
        items_sum = Coalesce(Sum('items__item_price'), Value(ZERO),
                             output_field=DecimalField(max_digits=12, decimal_places=0))
        mismatched = (self._receipts().annotate(items_sum=items_sum)
                      .exclude(total_price=F('items_sum'))
                      .exclude(receipt_number__in=list(self.set_totals))
                      .exclude(pk__in=zero_receipt_ids)
                      .order_by('id'))
        for receipt in mismatched:
            stats['found'] += 1
            self._manual('totals', f"чек {receipt.receipt_number}",
                         f"сумма чека {receipt.total_price} ₸, Σ позиций {receipt.items_sum} ₸ "
                         f"(--set-total {receipt.receipt_number}=СУММА)")

    def _set_total(self, number, amount):
        stats = self.stats['totals']
        label = f"чек {number} → {amount} ₸"
        receipt = Receipt.objects.filter(receipt_number=number).first()

        def plan():
            if receipt is None:
                raise _Skip('чек не найден')
            return self._plan_set_total(receipt, amount)

        ok, result = self._try_plan('totals', label, plan)
        if not ok:
            stats['found'] += 1
            return
        new_prices, rate = result
        if not new_prices:
            self.stdout.write(f"  {label}: уже верно, изменений нет")
            return
        stats['found'] += 1
        self.stdout.write(f"  {label}: было {receipt.total_price} ₸ (Σ позиций "
                          f"{receipt_total(receipt)} ₸), тариф {rate} ₸/кг")
        self._print_prices(new_prices, rate)
        if not self.fix:
            self.planned_prices.update((item.pk, price) for item, price in new_prices)
            self.planned_totals[receipt.pk] = amount
            return

        def apply():
            locked = Receipt.objects.select_for_update().get(pk=receipt.pk)
            fresh_prices, fresh_rate = self._plan_set_total(locked, amount)
            return self._apply_prices(locked, fresh_prices, fresh_rate)

        if self._run_atomic('totals', label, apply):
            stats['fixed'] += 1

    def _plan_set_total(self, receipt, amount):
        """[(позиция, новая цена)] и тариф; [] — чек уже приведён к сумме."""
        if receipt.source != Receipt.SOURCE_CARGO:
            raise _Skip('чек Di.Buyer — сумма всегда 0')
        items = list(receipt.items.order_by('id'))
        if not items:
            raise _Skip('в чеке нет позиций')
        if receipt.total_price == amount and receipt_total(receipt) == amount:
            return [], None
        if ReceiptItemPayment.objects.filter(item__in=items).exists():
            raise _Skip('по позициям есть оплаты — цену оплаченной позиции меняют в админке с причиной')
        weight = sum(((i.weight or ZERO) for i in items), ZERO)
        if weight <= 0:
            raise _Skip('нулевой вес позиций')
        parts = split_amount_by_weight(amount, [i.weight or ZERO for i in items])
        return list(zip(items, parts)), _rate(amount / weight)

    # ── 3. Оплачен без записей оплат ───────────────────────────────────────
    def _section_legacy_paid(self):
        self.stdout.write("\n3. Оплаченные чеки без записей оплат (→ legacy)")
        stats = self._new_stats('legacy')
        stats['amount'] = ZERO
        receipts = (self._receipts().filter(is_paid=True)
                    .exclude(items__payments__isnull=False)
                    .order_by('id'))
        for receipt in receipts:
            label = f"чек {receipt.receipt_number}"
            items = list(receipt.items.select_related('track_code').order_by('id'))
            unresolved = self._unresolved_zero_items(items)
            total = sum((self._price(i) for i in items), ZERO)
            if total <= 0 and not unresolved:
                continue
            stats['found'] += 1
            ok, _plan = self._try_plan('legacy', label,
                                       lambda r=receipt, it=items: self._check_settled(r, it))
            if not ok:
                continue
            if self.verbose:
                self.stdout.write(f"  {label}: {total} ₸")
            if not self.fix:
                self.planned_legacy.add(receipt.pk)
                stats['amount'] += total
                continue

            def apply(receipt=receipt):
                locked = Receipt.objects.select_for_update().get(pk=receipt.pk)
                if not locked.is_paid or ReceiptItemPayment.objects.filter(item__receipt=locked).exists():
                    raise _Skip('состояние изменилось во время миграции')
                self._check_settled(locked, list(locked.items.select_related('track_code').order_by('id')))
                allocations = [(item, item_due(item)) for item in locked.items.order_by('id')]
                created = record_payment(allocations, method=ReceiptItemPayment.METHOD_LEGACY,
                                         note=LEGACY_NOTE)
                return len(created)

            if self._run_atomic('legacy', label, apply):
                stats['fixed'] += 1
                stats['amount'] += total

    def _unresolved_zero_items(self, items):
        """Позиции без цены (с учётом плана разделов 1–2), которые должны иметь цену."""
        return [i for i in items
                if self._price(i) == 0 and not i.item_rate and (i.weight or ZERO) > 0
                and (i.track_code is None or i.track_code.rate_override is None)]

    def _check_settled(self, receipt, items):
        """_Unsettled, если сумма оплаченного чека не определена: legacy-оплата по
        таким ценам записала бы деньги, которых клиент не платил."""
        hint = f"--set-total {receipt.receipt_number}=СУММА, затем повторить --fix"
        unresolved = self._unresolved_zero_items(items)
        if unresolved:
            raise _Unsettled(f"оплачен, но {len(unresolved)} поз. без цены не восстановлены (раздел 1) — {hint}")
        total = sum((self._price(i) for i in items), ZERO)
        receipt_sum = self.planned_totals.get(receipt.pk, receipt.total_price)
        if receipt_sum != total:
            raise _Unsettled(f"оплачен, но сумма чека {receipt_sum} ₸ ≠ Σ позиций {total} ₸ — {hint}")

    # ── 4. Онлайн-платежи без раскладки ────────────────────────────────────
    def _section_epay(self):
        self.stdout.write("\n4. Оплаченные онлайн-платежи без раскладки по позициям")
        stats = self._new_stats('epay')
        payments = (EpayPayment.objects.filter(status=EpayPayment.STATUS_PAID, item_payments__isnull=True)
                    .select_related('receipt').order_by('id'))
        if self.since:
            payments = payments.filter(created_at__date__gte=self.since)
        for payment in payments:
            stats['found'] += 1
            label = f"платёж {payment.invoice_id} (чек {payment.receipt_number or '—'}, {payment.amount} ₸)"
            ok, allocations = self._try_plan('epay', label, lambda p=payment: self._plan_epay(p))
            if not ok:
                continue
            self.stdout.write(f"  {label}: раскладка по {len(allocations)} поз.")
            if not self.fix:
                continue

            def apply(payment=payment):
                locked = EpayPayment.objects.select_for_update().get(pk=payment.pk)
                if locked.status != EpayPayment.STATUS_PAID or locked.item_payments.exists():
                    raise _Skip('состояние изменилось во время миграции')
                fresh = self._plan_epay(locked)
                created = record_payment(fresh, method=ReceiptItemPayment.METHOD_CARD,
                                         epay_payment=locked)
                return len(created)

            if self._run_atomic('epay', label, apply):
                stats['fixed'] += 1

    def _plan_epay(self, payment):
        """[(позиция, сумма)] для платежа или _Skip с причиной."""
        if payment.amount_mismatch:
            raise _Skip('отмечено расхождение суммы — разбор вручную')
        if payment.allocation:
            allocations = _allocation_items(payment)
            if allocations is None:
                raise _Skip('позиции из раскладки удалены или Σ раскладки ≠ сумме платежа')
        else:
            receipt = payment.receipt
            if receipt is None:
                raise _Skip('чек удалён, раскладки нет')
            if receipt.source != Receipt.SOURCE_CARGO:
                raise _Skip('чек Di.Buyer')
            allocations = [(item, self._price(item)) for item in receipt.items.order_by('id')]
            allocations = [(item, amount) for item, amount in allocations if amount > 0]
            if sum((a for _i, a in allocations), ZERO) != payment.amount:
                raise _Skip('сумма платежа ≠ сумме позиций чека')
        receipt_ids = {item.receipt_id for item, _a in allocations}
        if payment.receipt_id:
            receipt_ids.add(payment.receipt_id)
        if (receipt_ids & self.planned_legacy
                or ReceiptItemPayment.objects.filter(item__receipt_id__in=receipt_ids).exists()):
            raise _Skip('у чека уже есть оплаты (в т.ч. legacy) — раскладка дала бы переплату')
        for item, amount in allocations:
            if amount > self._price(item):
                raise _Skip(f'сумма по позиции {item.display_track_code or item.pk} '
                            f'({amount} ₸) больше её цены ({self._price(item)} ₸)')
        return allocations

    # ── итог ───────────────────────────────────────────────────────────────
    def _summary(self, mode):
        titles = {
            'zero': '1. Позиции без цены',
            'totals': '2. Сумма чека ≠ Σ позиций',
            'legacy': '3. Оплачены без записей оплат',
            'epay': '4. Онлайн-платежи без раскладки',
        }
        action = 'исправлено' if self.fix else 'будет исправлено'
        self.stdout.write(f"\nИтог [{mode}]:")
        for key, title in titles.items():
            s = self.stats[key]
            fixed = s['fixed'] if self.fix else s['found'] - s['manual'] - s['errors']
            line = f"  {title}: найдено {s['found']}, {action} {fixed}, вручную {s['manual']}"
            if s['errors']:
                line += f", ошибок {s['errors']}"
            if key == 'legacy':
                line += f", сумма {s['amount']} ₸"
                if s['unsettled']:
                    line += (f"; оплачены, но сумма не сходится — решить до выката "
                             f"(--set-total): {s['unsettled']}")
            self.stdout.write(line)
        if self.fix:
            self.stdout.write(self.style.SUCCESS(f"Изменено записей: {self.changed}"))
        else:
            self.stdout.write(self.style.SUCCESS(
                "dry-run: ничего не записано; список чеков раздела 3 — с -v 2, применить — --fix"))

