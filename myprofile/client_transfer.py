"""Перенос данных клиента с одного аккаунта на другой («Сервис → Перенос данных»).

Сценарий: у клиента появился второй аккаунт (обычно логин, отличающийся только
регистром: оператор прихода ввёл «ivan», а клиент зарегистрирован как «IVAN»),
и трек-коды / чеки уходили не на тот аккаунт.

Правило переноса: данные меняют владельца НА МЕСТЕ, ничего не пересоздаётся.
- Трек-коды переносятся queryset.update() — мимо сигнала смены владельца
  (signals._relocate_receipt_item), который вынул бы позицию в новый pending-чек;
- Чеки переносятся целиком: номер, QR, статус, доставка (Receipt.delivery),
  приёмка на ПВЗ и оплата сохраняются, поэтому уже доставленный чек не
  возвращается в «Доставку»;
- после переноса pending-чеки получателя приводятся к правилу ПВЗ
  (sync_pending_receipts_for_user): дубли на (дата, ПВЗ) сливаются, метка — по
  ПВЗ получателя. Уехавшие/выданные чеки заморожены и не меняются (решение D4);
- исходные логины в приходах (Arrival.raw_data, ArrivalSessionItem) заменяются,
  иначе «Актуализировать приход» вернул бы трек-коды старому аккаунту.

Операция атомарна и под пост-контрактом: при нарушении откатывается целиком.
"""
import logging
from dataclasses import dataclass, field

from django.db import transaction
from django.db.models.functions import Lower
from django.utils.translation import gettext as _

from myprofile.execution_validator import validate_execution
from myprofile.execution_validator.contracts import Severity, contract, require

logger = logging.getLogger(__name__)


class TransferError(Exception):
    """Перенос невозможен (те же аккаунты, сотрудник и т.п.)."""


@dataclass
class TransferSummary:
    tracks: int = 0
    archived_tracks: int = 0
    receipts: int = 0
    qr_codes: int = 0
    packages: int = 0
    extraditions: int = 0
    storage_cells: int = 0
    buyer_orders: int = 0
    chats: int = 0
    payments: int = 0
    merged_pending: int = 0
    source_deactivated: bool = False
    # Ячейки, которые не перенесены: у получателя уже есть ячейка на том же ПВЗ
    cell_conflicts: list = field(default_factory=list)

    @property
    def total(self):
        return (self.tracks + self.archived_tracks + self.receipts + self.packages
                + self.extraditions + self.storage_cells + self.buyer_orders + self.payments)


def _is_staff_account(user):
    if user.is_superuser or user.is_staff:
        return True
    profile = getattr(user, 'userprofile', None)
    return bool(profile and profile.is_staff)


def find_user_by_login(login):
    """Аккаунт по логину: точное совпадение, иначе единственное без учёта регистра.

    Для формы переноса, где оба логина-двойника существуют («ivan» и «IVAN»),
    нужен именно точный логин; без учёта регистра ищем, только если совпадение одно.
    """
    from django.contrib.auth.models import User

    login = (login or '').strip()
    if not login:
        return None
    user = User.objects.filter(username=login).first()
    if user is not None:
        return user
    matches = list(User.objects.filter(username__iexact=login)[:2])
    return matches[0] if len(matches) == 1 else None


def case_twins(user):
    """Другие аккаунты с тем же логином без учёта регистра."""
    from django.contrib.auth.models import User

    return User.objects.filter(username__iexact=user.username).exclude(pk=user.pk)


def duplicate_login_groups(limit=50):
    """Группы аккаунтов, чьи логины совпадают без учёта регистра (для страницы переноса)."""
    from django.contrib.auth.models import User
    from django.db.models import Count

    keys = list(
        User.objects.annotate(login_key=Lower('username'))
        .values('login_key').annotate(n=Count('id')).filter(n__gt=1)
        .order_by('login_key').values_list('login_key', flat=True)[:limit]
    )
    if not keys:
        return []
    users = (User.objects.annotate(login_key=Lower('username'), n_tracks=Count('trackcode'))
             .filter(login_key__in=keys).select_related('userprofile').order_by('login_key', 'id'))
    groups = {}
    for u in users:
        groups.setdefault(u.login_key, []).append(u)
    result = []
    for members in groups.values():
        # Основной аккаунт — активный и зарегистрированный, остальные — источники
        target = min(members, key=lambda u: (
            not u.is_active, not getattr(getattr(u, 'userprofile', None), 'is_registered', False), u.id))
        result.append({'users': members, 'target': target,
                       'sources': [u for u in members if u.pk != target.pk]})
    return result


# ─────────────────────────────────────────────────────
# Данные аккаунта для страницы переноса и сверка результата
# ─────────────────────────────────────────────────────

# Вид данных → (модель, поле владельца). Используется и для снимка «что переносим»,
# и для сверки после переноса: запись успешно перенесена, если её владелец — получатель.
def _owned_kinds():
    from dibuyer.models import BuyerOrder
    from myprofile.models import (
        ArchivedTrackCode, Extradition, ExtraditionPackage, Receipt, StorageCell, TrackCode,
    )
    from payments.models import EpayPayment

    return {
        'tracks': (TrackCode.all_objects, 'owner_id'),
        'receipts': (Receipt.objects, 'owner_id'),
        'archived_tracks': (ArchivedTrackCode.objects, 'owner_id'),
        'packages': (ExtraditionPackage.objects, 'user_id'),
        'extraditions': (Extradition.objects, 'user_id'),
        'storage_cells': (StorageCell.objects, 'user_id'),
        'buyer_orders': (BuyerOrder.objects, 'client_id'),
        'payments': (EpayPayment.objects, 'user_id'),
    }


def account_data(user):
    """Все переносимые данные аккаунта — секции для таблицы «Откуда / Куда».
    Секция: key, title, columns, rows (id + значения ячеек)."""
    from dibuyer.models import BuyerOrder
    from myprofile.models import (
        ArchivedTrackCode, Extradition, ExtraditionPackage, Receipt, StorageCell, TrackCode,
    )
    from myprofile.receipt_lifecycle import STATUS_DISPLAY as RECEIPT_STATUS
    from payments.models import EpayPayment

    track_status = dict(TrackCode.STATUS_CHOICES)
    order_status = dict(BuyerOrder.STATUS_CHOICES)
    payment_status = dict(EpayPayment.STATUS_CHOICES)

    def section(key, title, columns, rows):
        return {'key': key, 'title': title, 'columns': columns, 'rows': rows}

    tracks = TrackCode.all_objects.filter(owner=user).order_by('-update_date', '-id').values(
        'id', 'track_code', 'status', 'weight', 'is_archived', 'receiptitem__receipt__receipt_number')
    receipts = Receipt.objects.filter(owner=user).order_by('-created_at', '-id').values(
        'id', 'receipt_number', 'created_at', 'status', 'total_price', 'pickup_point', 'delivery_id')
    return [
        section('tracks', _("Трек-коды"), [_("Трек-код"), _("Статус"), _("Вес"), _("Чек")], [
            {'id': t['id'], 'cells': [
                t['track_code'],
                str(track_status.get(t['status'], t['status'])) + (f" · {_('архив')}" if t['is_archived'] else ''),
                t['weight'] if t['weight'] is not None else '—',
                t['receiptitem__receipt__receipt_number'] or '—',
            ]} for t in tracks]),
        section('receipts', _("Чеки"), [_("Номер"), _("Дата"), _("Статус"), _("Сумма"), _("ПВЗ")], [
            {'id': r['id'], 'cells': [
                r['receipt_number'], r['created_at'].strftime('%d.%m.%Y') if r['created_at'] else '—',
                str(RECEIPT_STATUS.get(r['status'], r['status'])) + (f" · {_('доставка')}" if r['delivery_id'] else ''),
                r['total_price'], r['pickup_point'] or '—',
            ]} for r in receipts]),
        section('archived_tracks', _("Архивные трек-коды (старая таблица)"), [_("Трек-код"), _("Статус")], [
            {'id': a['id'], 'cells': [a['track_code'], str(track_status.get(a['status'], a['status']))]}
            for a in ArchivedTrackCode.objects.filter(owner=user).values('id', 'track_code', 'status')]),
        section('packages', _("Пакеты выдачи"), [_("Штрихкод"), _("Выдан")], [
            {'id': p['id'], 'cells': [p['barcode'], _("да") if p['is_issued'] else _("нет")]}
            for p in ExtraditionPackage.objects.filter(user=user).order_by('-id').values('id', 'barcode', 'is_issued')]),
        section('extraditions', _("Выдачи"), [_("№"), _("Дата"), _("ПВЗ")], [
            {'id': e['id'], 'cells': [e['id'], e['created_at'].strftime('%d.%m.%Y'), e['pickup_point']]}
            for e in Extradition.objects.filter(user=user).order_by('-id').values('id', 'created_at', 'pickup_point')]),
        section('storage_cells', _("Ячейки хранения"), [_("ПВЗ"), _("Ячейка")], [
            {'id': c.id, 'cells': [str(c.pickup_point), c.display_number]}
            for c in StorageCell.objects.filter(user=user).select_related('pickup_point')]),
        section('buyer_orders', _("Заявки Di.Buyer"), [_("№"), _("Статус")], [
            {'id': o['id'], 'cells': [o['id'], str(order_status.get(o['status'], o['status']))]}
            for o in BuyerOrder.objects.filter(client=user).order_by('-id').values('id', 'status')]),
        section('payments', _("Платежи"), [_("Заказ"), _("Сумма"), _("Статус")], [
            {'id': p['id'], 'cells': [p['invoice_id'], p['amount'], str(payment_status.get(p['status'], p['status']))]}
            for p in EpayPayment.objects.filter(user=user).order_by('-id').values('id', 'invoice_id', 'amount', 'status')]),
    ]


def transfer_snapshot(source):
    """Что переносится: id записей каждого вида + номера чеков (для сверки слитых)."""
    from myprofile.models import Receipt

    ids = {key: list(manager.filter(**{field: source.pk}).values_list('id', flat=True))
           for key, (manager, field) in _owned_kinds().items()}
    numbers = dict(Receipt.objects.filter(pk__in=ids['receipts']).values_list('id', 'receipt_number'))
    return {'ids': ids, 'receipt_numbers': {str(k): v for k, v in numbers.items()}}


def verify_transfer(snapshot, target):
    """Итог по каждой перенесённой записи: {вид: {id: ok}} и слитые pending-чеки
    [(номер, номер чека-хранителя или None)]. Запись перенесена, если её владелец —
    получатель; pending-чек, слитый с чеком получателя, — если его QR ведёт к чеку получателя."""
    from myprofile.models import ReceiptQrCode

    status = {}
    merged = []
    for key, (manager, field) in _owned_kinds().items():
        wanted = snapshot['ids'].get(key, [])
        owners = dict(manager.filter(pk__in=wanted).values_list('id', field))
        status[key] = {pk: owners.get(pk) == target.pk for pk in wanted if pk in owners}
        if key == 'receipts':
            for pk in wanted:
                if pk in owners:
                    continue
                number = snapshot['receipt_numbers'].get(str(pk))
                qr = (ReceiptQrCode.objects.filter(code=number)
                      .select_related('superseded_by').first()) if number else None
                keeper = qr.superseded_by if qr else None
                ok = keeper is not None and keeper.owner_id == target.pk
                merged.append({'number': number or f'#{pk}', 'into': keeper.receipt_number if keeper else None,
                               'ok': ok})
    return status, merged


# ─────────────────────────────────────────────────────
# Пост-контракт
# ─────────────────────────────────────────────────────

@contract(severity=Severity.CRITICAL)
def client_transfer_leaves_nothing_behind(ctx):
    """После переноса у исходного аккаунта нет ни трек-кодов, ни чеков, а в чеках
    получателя нет позиций чужого владельца."""
    from myprofile.models import Receipt, ReceiptItem, TrackCode

    source, target = ctx.args[0], ctx.args[1]
    left_tracks = TrackCode.all_objects.filter(owner=source).count()
    left_receipts = Receipt.objects.filter(owner=source).count()
    foreign = list(
        ReceiptItem.objects.filter(receipt__owner=target, track_code__isnull=False)
        .exclude(track_code__owner=target)
        .values_list('track_code__track_code', flat=True)[:20]
    )
    require(
        not left_tracks and not left_receipts and not foreign,
        f"Перенос #{source.pk} → #{target.pk}: у исходного аккаунта осталось треков "
        f"{left_tracks}, чеков {left_receipts}; чужие позиции в чеках получателя: {foreign}",
        source_id=source.pk, target_id=target.pk,
        left_tracks=left_tracks, left_receipts=left_receipts, foreign=foreign,
    )


# ─────────────────────────────────────────────────────
# Перенос
# ─────────────────────────────────────────────────────

def _replace_arrival_logins(track_ids, codes, target):
    """Логин владельца в приходах (raw_data и строки сессий) → логин получателя."""
    from myprofile.models import Arrival, ArrivalSessionItem

    if not codes:
        return
    ArrivalSessionItem.objects.filter(track_code__in=codes).update(owner_name=target.username)
    code_set = set(codes)
    for arrival in Arrival.objects.filter(track_codes__in=track_ids).distinct():
        raw = arrival.raw_data
        if not raw or 'track_codes' not in raw or 'usernames' not in raw:
            continue
        usernames = raw['usernames']
        changed = False
        for i, code in enumerate(raw['track_codes']):
            if code in code_set and i < len(usernames) and usernames[i] != target.username:
                usernames[i] = target.username
                changed = True
        if changed:
            arrival.raw_data = raw
            arrival.save(update_fields=['raw_data'])


def _transfer_dibuyer_chats(source, target):
    """Чаты Di.Buyer: ветки заявок уходят вместе с заявками; общий чат — один на
    клиента, поэтому при наличии у получателя своего общего чата сообщения
    сливаются в него."""
    from django.db.models import F
    from dibuyer.models import DibuyerChat, DibuyerMessage

    DibuyerMessage.objects.filter(
        chat__client=source, sender=source).update(sender=target)
    moved = DibuyerChat.objects.filter(client=source, order__isnull=False).update(client=target)

    src_general = DibuyerChat.objects.filter(client=source, order__isnull=True).first()
    if src_general is None:
        return moved
    dst_general = DibuyerChat.objects.filter(client=target, order__isnull=True).first()
    if dst_general is None:
        src_general.client = target
        src_general.save(update_fields=['client'])
        return moved + 1

    src_general.messages.update(chat=dst_general)
    last = max(filter(None, [src_general.last_message_at, dst_general.last_message_at]), default=None)
    DibuyerChat.objects.filter(pk=dst_general.pk).update(
        client_unread=F('client_unread') + src_general.client_unread,
        staff_unread=F('staff_unread') + src_general.staff_unread,
        last_message_at=last,
    )
    src_general.delete()
    return moved + 1


def _transfer_storage_cells(source, target, summary):
    """Ячейка хранения — одна на (ПВЗ, клиент): переносится, если у получателя
    на этом ПВЗ ячейки нет; иначе остаётся, а оператору сообщается, откуда
    переложить посылки."""
    from myprofile.models import StorageCell

    target_cells = {c.pickup_point_id: c for c in StorageCell.objects.filter(user=target)}
    for cell in StorageCell.objects.filter(user=source).select_related('pickup_point'):
        existing = target_cells.get(cell.pickup_point_id)
        if existing is not None:
            summary.cell_conflicts.append({
                'pickup': str(cell.pickup_point),
                'source_cell': cell.display_number,
                'target_cell': existing.display_number,
            })
            continue
        cell.user = target
        cell.save(update_fields=['user'])
        target_cells[cell.pickup_point_id] = cell
        summary.storage_cells += 1


@validate_execution(post=[client_transfer_leaves_nothing_behind])
def transfer_client_data(source, target, changed_by=None, deactivate_source=False):
    """Переносит все данные клиента source на target без пересоздания чеков.

    Возвращает TransferSummary. Поднимает TransferError, если перенос
    недопустим; ExecutionValidationError — если нарушен контракт (всё откатывается).
    """
    from dibuyer.models import BuyerOrder
    from myprofile.models import (
        ArchivedTrackCode, Extradition, ExtraditionPackage, Receipt, ReceiptQrCode, TrackCode,
    )
    from myprofile.receipt_pickup import sync_pending_receipts_for_user
    from payments.models import EpayPayment

    if source is None or target is None:
        raise TransferError(_("Не выбран аккаунт."))
    if source.pk == target.pk:
        raise TransferError(_("Исходный аккаунт и получатель совпадают."))
    if _is_staff_account(source) or _is_staff_account(target):
        raise TransferError(_("Перенос возможен только между клиентскими аккаунтами."))

    summary = TransferSummary()
    with transaction.atomic():
        tracks = TrackCode.all_objects.filter(owner=source)
        track_rows = list(tracks.values_list('id', 'track_code'))
        track_ids = [pk for pk, _code in track_rows]
        # update() — мимо сигналов: позиции остаются в своих чеках
        summary.tracks = TrackCode.all_objects.filter(pk__in=track_ids).update(owner=target)
        _replace_arrival_logins(track_ids, [code for _pk, code in track_rows], target)
        summary.archived_tracks = ArchivedTrackCode.objects.filter(owner=source).update(owner=target)

        # update() — мимо Receipt.save(): у финализированного чека меняется только владелец
        summary.receipts = Receipt.objects.filter(owner=source).update(owner=target)
        summary.qr_codes = ReceiptQrCode.objects.filter(owner=source).update(owner=target)
        summary.packages = ExtraditionPackage.objects.filter(user=source).update(user=target)
        summary.extraditions = Extradition.objects.filter(user=source).update(user=target)
        _transfer_storage_cells(source, target, summary)

        summary.buyer_orders = BuyerOrder.objects.filter(client=source).update(client=target)
        summary.chats = _transfer_dibuyer_chats(source, target)
        summary.payments = EpayPayment.objects.filter(user=source).update(user=target)

        # Pending-чеки обоих аккаунтов теперь у получателя: дубли на (дата, ПВЗ)
        # сливаются, метка — по его ПВЗ. Отказ контракта откатывает весь перенос.
        sync = sync_pending_receipts_for_user(target)
        summary.merged_pending = sync.merged

        if deactivate_source and source.is_active:
            source.is_active = False
            source.save(update_fields=['is_active'])
            summary.source_deactivated = True

    logger.info(
        "Перенос данных клиента %s (#%s) → %s (#%s), выполнил %s: треков %s, чеков %s, "
        "пакетов %s, заявок Di.Buyer %s, деактивирован: %s",
        source.username, source.pk, target.username, target.pk,
        getattr(changed_by, 'username', changed_by), summary.tracks, summary.receipts,
        summary.packages, summary.buyer_orders, summary.source_deactivated,
    )
    return summary
