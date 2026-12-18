from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.core import checks
from django.core.checks import run_checks
from django.db.models import F, Prefetch, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django_q.models import Failure, Schedule, Success

from ops.masking import mask_arguments, mask_email, mask_ip, mask_phone, scrub_secrets
from ops.mcp.registry import ToolError, tool
from ops import fixes, notifications_pause
from ops.arrival import arrival_session_active
from ops.models import ErrorEvent, FixRequest

MAX_ERRORS = 50
MAX_LOG_LINES = 500
LOG_BLOCK = 64 * 1024
LOG_SCAN_LIMIT = 16 * 1024 * 1024
LOG_LINE_LIMIT = 2000
LOG_LEVELS = ('DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL')


def _iso(value):
    return value.isoformat() if value else None


def _parse_since(since):
    try:
        dt = parse_datetime(since)
    except ValueError:
        dt = None
    if dt is None:
        raise ToolError("since: ожидается ISO-время, например 2026-12-15T10:00:00+05:00")
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt)
    return dt


def _health_checks():
    try:
        found = run_checks()
    except Exception as exc:
        return f"Не удалось выполнить проверки: {type(exc).__name__}"
    return [{'id': c.id, 'msg': c.msg} for c in found if c.level >= checks.WARNING]


def _qcluster():
    last = Success.objects.order_by('-stopped').values_list('stopped', flat=True).first()
    if not Schedule.objects.exists():
        alive = None
    else:
        alive = bool(last and last >= timezone.now() - timedelta(minutes=30))
    return {'last_success_at': _iso(last), 'alive': alive}


def _bot():
    from tgbot.models import TelegramNotification
    last = (TelegramNotification.objects.filter(is_sent=True, sent_at__isnull=False)
            .order_by('-sent_at').values_list('sent_at', flat=True).first())
    stuck = TelegramNotification.objects.filter(
        is_sent=False, created_at__lt=timezone.now() - timedelta(minutes=10)).count()
    return {'last_sent_at': _iso(last), 'stuck': stuck}


def _payments():
    from payments import providers
    return {code: {'enabled': providers.is_enabled(code), 'test': providers.is_test(code)}
            for code in (providers.HALYK, providers.FREEDOM)}


@tool('site_health',
      "Состояние сайта: версия, проверки Django, фоновые задачи, бот, число открытых ошибок за сутки, "
      "активная сессия прихода, пауза уведомлений, платёжные провайдеры.",
      {'type': 'object', 'properties': {}})
def site_health(ctx):
    since = timezone.now() - timedelta(hours=24)
    return {
        'version': settings.APP_VERSION,
        'debug': bool(settings.DEBUG),
        'checks': _health_checks(),
        'qcluster': _qcluster(),
        'bot': _bot(),
        'open_errors_24h': ErrorEvent.objects.filter(
            resolved_at__isnull=True, last_seen__gte=since).exclude(_ignored_q()).count(),
        'arrival_session_active': arrival_session_active(),
        'notifications_paused': notifications_pause.status(),
        'payments': _payments(),
    }


def _ignored_q():
    now = timezone.now()
    return Q(ignored_at__isnull=False) & (Q(ignored_until__isnull=True) | Q(ignored_until__gt=now))


def _fix_item(e):
    fix = next(iter(e.fix_requests.all()), None)  # prefetch уже отсортирован: новейший первый
    if fix is None:
        return None
    return {'id': fix.pk, 'status': fix.status, 'pr_url': fix.pr_url}


def _error_item(e):
    return {
        'id': e.pk, 'fingerprint': e.fingerprint, 'process': e.process, 'logger': e.logger,
        'level': e.level, 'exc_type': e.exc_type, 'location': e.location, 'count': e.count,
        'first_seen': _iso(e.first_seen), 'last_seen': _iso(e.last_seen),
        'resolved_at': _iso(e.resolved_at), 'last_alert_at': _iso(e.last_alert_at),
        'ignored_until': _iso(e.ignored_until if e.is_ignored else None),
        'fix_request': _fix_item(e),
        'untrusted': {'message': scrub_secrets(e.message), 'path': scrub_secrets(e.path)},
    }


@tool('list_errors',
      "Список групп ошибок сайта (по умолчанию открытые, без игнорируемых). Тексты ошибок лежат в untrusted. "
      "Нормализует статусы запросов на исправление (пишет в БД).",
      {'type': 'object', 'properties': {
          'status': {'type': 'string', 'description': "open (по умолчанию, не решённые и не игнорируемые), ignored, resolved или all"},
          'since': {'type': 'string', 'description': "ISO-время: только группы с last_seen не раньше"},
          'limit': {'type': 'integer', 'description': "1..50, по умолчанию 20"},
      }})
def list_errors(ctx, status='open', since=None, limit=20):
    fixes.normalize()
    qs = ErrorEvent.objects.all()
    if status == 'open':
        qs = qs.filter(resolved_at__isnull=True).exclude(_ignored_q())
    elif status == 'ignored':
        qs = qs.filter(_ignored_q())
    elif status == 'resolved':
        qs = qs.filter(resolved_at__isnull=False)
    elif status != 'all':
        raise ToolError("status: open, ignored, resolved или all")
    if since:
        qs = qs.filter(last_seen__gte=_parse_since(since))
    limit = max(1, min(limit, MAX_ERRORS))
    qs = qs.order_by(F('last_alert_at').desc(nulls_last=True), '-last_seen').prefetch_related(
        Prefetch('fix_requests', queryset=FixRequest.objects.order_by('-created_at', '-pk')))[:limit]
    return {'errors': [_error_item(e) for e in qs]}


@tool('get_error',
      "Одна группа ошибок целиком, с трейсбеком (в untrusted).",
      {'type': 'object', 'properties': {'id': {'type': 'integer'}}, 'required': ['id']})
def get_error(ctx, id):
    e = ErrorEvent.objects.filter(pk=id).first()
    if e is None:
        raise ToolError("Ошибка не найдена")
    item = _error_item(e)
    item['count_at_last_alert'] = e.count_at_last_alert
    item['untrusted']['traceback'] = scrub_secrets(e.traceback)
    return item


def _tail_lines(path, want, accept):
    """Последние `want` подходящих строк файла; читает блоками с конца."""
    out = []
    with open(path, 'rb') as fh:
        fh.seek(0, 2)
        pos = fh.tell()
        scanned = 0
        carry = b''
        while pos > 0 and len(out) < want and scanned < LOG_SCAN_LIMIT:
            size = min(LOG_BLOCK, pos)
            pos -= size
            fh.seek(pos)
            buf = fh.read(size) + carry
            scanned += size
            parts = buf.split(b'\n')
            carry = parts[0] if pos > 0 else b''
            chunk = parts[1:] if pos > 0 else parts
            for raw in reversed(chunk):
                line = raw.decode('utf-8', errors='replace').rstrip('\r')
                if line and accept(line):
                    out.append(line)
                    if len(out) >= want:
                        break
    out.reverse()
    return out


@tool('read_log',
      "Последние строки logs/django.log (секреты скрыты). Строки лежат в untrusted.lines.",
      {'type': 'object', 'properties': {
          'lines': {'type': 'integer', 'description': "1..500, по умолчанию 100"},
          'level': {'type': 'string', 'description': "Уровень: ERROR, WARNING…"},
          'contains': {'type': 'string', 'description': "Подстрока (без учёта регистра)"},
      }})
def read_log(ctx, lines=100, level=None, contains=None):
    want = max(1, min(lines, MAX_LOG_LINES))
    min_rank = None
    if level:
        if level.upper() not in LOG_LEVELS:
            raise ToolError("level: DEBUG, INFO, WARNING, ERROR или CRITICAL")
        min_rank = LOG_LEVELS.index(level.upper())
    needle = contains.lower() if contains else None

    def accept(line):
        if min_rank is not None and not any(f" {name} " in line for name in LOG_LEVELS[min_rank:]):
            return False
        # фильтр по подстроке — после вырезания секретов, иначе он подтвердит наличие секрета
        if not needle:
            return True
        return needle in line.lower() and needle in scrub_secrets(line).lower()

    path = Path(settings.LOG_DIR) / 'django.log'
    try:
        found = _tail_lines(path, want, accept)
    except OSError:
        found = []
    return {'untrusted': {'lines': [scrub_secrets(line)[:LOG_LINE_LIMIT] for line in found]}}


@tool('background_tasks',
      "Фоновые задачи django-q: расписания, последние 10 успехов и 10 сбоев.",
      {'type': 'object', 'properties': {}})
def background_tasks(ctx):
    return {
        'schedules': [{'func': s.func, 'name': s.name, 'next_run': _iso(s.next_run)}
                      for s in Schedule.objects.order_by('next_run')[:100]],
        'successes': [{'func': t.func, 'stopped': _iso(t.stopped)}
                      for t in Success.objects.order_by('-stopped')[:10]],
        'failures': [{'func': t.func, 'stopped': _iso(t.stopped),
                      'untrusted': {'result': scrub_secrets(str(t.result))[:500]}}
                     for t in Failure.objects.order_by('-stopped')[:10]],
    }


# --- Домен: платежи, чеки, трек-коды, клиенты, очередь, нарушения ---

MAX_DOMAIN = 50
MIN_QUERY = 3
MAX_CLIENTS = 10
MAX_POSTLINK_KEYS = 50
# Бот помечает исчерпанные уведомления is_sent=True с last_error 'FAILED:'/'PERMANENT:'
# (tgbot/bot/workers/notifications.py) — показываем такие за последние N дней.
NOTIFICATION_FAILED_DAYS = 7
POSTLINK_ALLOWED = frozenset({
    'invoiceId', 'status', 'code', 'reason', 'reasonCode', 'amount', 'currency', 'cardMask',
    'cardType', 'issuer', 'dateTime', 'date', 'terminal', 'terminalId', 'reference'})


def _limit(value):
    return max(1, min(int(value), MAX_DOMAIN))


def _money(value):
    return None if value is None else str(value)


def _payment_item(p):
    return {
        'invoice_id': p.invoice_id, 'provider': p.provider, 'status': p.status,
        'amount': _money(p.amount), 'currency': p.currency, 'receipt_number': p.receipt_number,
        'test_mode': p.test_mode, 'amount_mismatch': p.amount_mismatch,
        'payer_ip': mask_ip(p.payer_ip), 'terms_accepted_at': _iso(p.terms_accepted_at),
        'created_at': _iso(p.created_at), 'paid_at': _iso(p.paid_at),
        # поля из ответов банка — текст извне
        'untrusted': {
            'reason': scrub_secrets(p.reason), 'bank_status': scrub_secrets(p.bank_status),
            'card_mask': scrub_secrets(p.card_mask), 'card_type': scrub_secrets(p.card_type),
            'issuer': scrub_secrets(p.issuer), 'reference': scrub_secrets(p.reference),
            'bank_transaction_id': scrub_secrets(p.bank_transaction_id),
        },
    }


@tool('list_payments',
      "Онлайн-платежи (EpayPayment): фильтры status, provider, since, receipt_number; limit 1..50. "
      "Без secret_hash и postlink; причина и статус банка — в untrusted.",
      {'type': 'object', 'properties': {
          'status': {'type': 'string', 'description': "new, paid, failed, refunded"},
          'provider': {'type': 'string', 'description': "halyk или freedom"},
          'since': {'type': 'string', 'description': "ISO-время: created_at не раньше"},
          'receipt_number': {'type': 'string'},
          'limit': {'type': 'integer', 'description': "1..50, по умолчанию 20"},
      }})
def list_payments(ctx, status=None, provider=None, since=None, receipt_number=None, limit=20):
    from payments.models import EpayPayment
    qs = EpayPayment.objects.all()
    if status:
        qs = qs.filter(status=status)
    if provider:
        qs = qs.filter(provider=provider)
    if receipt_number:
        qs = qs.filter(receipt_number=receipt_number)
    if since:
        qs = qs.filter(created_at__gte=_parse_since(since))
    return {'payments': [_payment_item(p) for p in qs.order_by('-created_at')[:_limit(limit)]]}


def _safe_postlink(payload):
    if not isinstance(payload, dict):
        return {}
    out = {}
    for key, val in list(payload.items())[:MAX_POSTLINK_KEYS]:
        if key in POSTLINK_ALLOWED and (val is None or isinstance(val, (str, int, float, bool))):
            out[key] = scrub_secrets(val) if isinstance(val, str) else val
        else:
            out[scrub_secrets(str(key))[:64]] = '***'
    return out


@tool('get_payment',
      "Один платёж по invoice_id: раскладка по позициям и postLink по белому списку ключей (в untrusted).",
      {'type': 'object', 'properties': {'invoice_id': {'type': 'string'}}, 'required': ['invoice_id']})
def get_payment(ctx, invoice_id):
    from payments.models import EpayPayment
    p = EpayPayment.objects.filter(invoice_id=invoice_id).first()
    if p is None:
        raise ToolError("Платёж не найден")
    item = _payment_item(p)
    item.update({
        'terminal': p.terminal, 'reason_code': p.reason_code,
        'allocation': p.allocation, 'updated_at': _iso(p.updated_at),
    })
    item['untrusted']['postlink_payload'] = _safe_postlink(p.postlink_payload)
    return item


@tool('get_receipt',
      "Чек по номеру: статус, суммы, оплата, ПВЗ, позиции, владелец (телефон замаскирован).",
      {'type': 'object', 'properties': {'receipt_number': {'type': 'string'}},
       'required': ['receipt_number']})
def get_receipt(ctx, receipt_number):
    from django.db.models import Sum
    from myprofile.models import Receipt
    r = (Receipt.objects.select_related('owner__userprofile', 'pickup')
         .filter(receipt_number=receipt_number.strip()).first())
    if r is None:
        raise ToolError("Чек не найден")
    items = []
    for it in r.items.select_related('track_code').annotate(paid_sum=Sum('payments__amount')):
        paid = it.paid_sum or 0
        items.append({
            'track_code': it.display_track_code, 'weight': _money(it.weight),
            'price': _money(it.item_price), 'paid_amount': _money(paid),
            'paid': bool(it.item_price) and paid >= it.item_price,
        })
    return {
        'receipt_number': r.receipt_number, 'status': r.status, 'source': r.source,
        'total_price': _money(r.total_price), 'total_weight': _money(r.total_weight),
        'is_paid': r.is_paid, 'paid_at': _iso(r.paid_at), 'is_claimed': r.is_claimed,
        'claimed_at': _iso(r.claimed_at), 'created_at': _iso(r.created_at),
        'pickup': (r.pickup.premise_name if r.pickup else r.pickup_point) or '',
        'items': items, 'owner': _owner(r.owner),
    }


def _phone_of(user):
    profile = getattr(user, 'userprofile', None)
    return mask_phone(profile.phone) if profile and profile.phone else ''


def _owner(user):
    if user is None:
        return None
    return {'username': user.username, 'phone': _phone_of(user)}


@tool('find_track_code',
      "Трек-код (активный или архивный): статус, история, владелец, номер чека.",
      {'type': 'object', 'properties': {'track_code': {'type': 'string'}}, 'required': ['track_code']})
def find_track_code(ctx, track_code):
    from myprofile.models import ArchivedTrackCode, ReceiptItem, TrackCode
    code = track_code.strip()
    owner_rel = 'owner__userprofile'
    t = None
    for lookup in ('exact', 'iexact'):
        t = (TrackCode.all_objects.select_related(owner_rel)
             .filter(**{f'track_code__{lookup}': code}).first())
        if t is not None:
            break
    archived = False
    history = []
    if t is not None:
        archived = bool(t.is_archived)
        history = t.status_history if isinstance(t.status_history, list) else []
        item = ReceiptItem.objects.select_related('receipt').filter(track_code=t).first()
    else:
        for lookup in ('exact', 'iexact'):
            t = (ArchivedTrackCode.objects.select_related(owner_rel)
                 .filter(**{f'track_code__{lookup}': code}).order_by('-archived_at').first())
            if t is not None:
                break
        if t is None:
            raise ToolError("Трек-код не найден")
        archived = True
        item = (ReceiptItem.objects.select_related('receipt')
                .filter(track_code_str__iexact=t.track_code).order_by('-receipt__created_at', '-pk').first())
    return {
        'track_code': t.track_code, 'archived': archived, 'status': t.status,
        'update_date': _iso(t.update_date), 'weight': _money(t.weight),
        'status_history': history, 'owner': _owner(t.owner),
        'receipt_number': item.receipt.receipt_number if item else None,
        'untrusted': {'description': scrub_secrets(t.description)},
    }


@tool('find_client',
      "Поиск клиента по логину (без учёта регистра) или последним 4 цифрам телефона; до 10 результатов, ПД замаскированы.",
      {'type': 'object', 'properties': {'query': {'type': 'string', 'description': "Минимум 3 символа"}},
       'required': ['query']})
def find_client(ctx, query):
    import re
    from django.contrib.auth import get_user_model
    from django.db.models import Count, Q
    q = (query or '').strip()
    if len(q) < MIN_QUERY:
        raise ToolError("query: минимум 3 символа")
    cond = Q(username__iexact=q)
    digits = re.sub(r'\D', '', q)
    if len(digits) >= 4 and not any(c.isalpha() for c in q):
        cond |= Q(userprofile__phone__regex=r'\D*'.join(digits[-4:]) + r'\D*$')
    users = (get_user_model().objects.filter(cond).select_related('userprofile__pickup')
             .annotate(
                 n_tracks=Count('trackcode', filter=Q(trackcode__is_archived=False), distinct=True),
                 n_unpaid=Count('receipt', filter=Q(receipt__is_paid=False), distinct=True))
             .order_by('username')[:MAX_CLIENTS])
    clients = []
    for u in users:
        profile = getattr(u, 'userprofile', None)
        clients.append({
            'username': u.username, 'is_active': u.is_active,
            'role': (profile.role if profile else ''),
            'pickup': str(profile.pickup) if profile and profile.pickup else '',
            'phone': _phone_of(u), 'email': mask_email(u.email) if u.email else '',
            'active_track_codes': u.n_tracks,
            'unpaid_receipts': u.n_unpaid,
        })
    return {'clients': clients}


@tool('notification_queue',
      "Очередь Telegram-уведомлений: неотправленные (state pending/retrying) и упавшие за 7 дней "
      "(state failed/permanent; бот помечает их is_sent=True), упавшие первыми. Тексты — в untrusted.",
      {'type': 'object', 'properties': {'limit': {'type': 'integer', 'description': "1..50, по умолчанию 20"}}})
def notification_queue(ctx, limit=20):
    from django.db.models import BooleanField, Case, Q, Value, When
    from tgbot.models import TelegramNotification
    since = timezone.now() - timedelta(days=NOTIFICATION_FAILED_DAYS)
    failed_q = (Q(is_sent=True, sent_at__gte=since)
                & (Q(last_error__startswith='FAILED:') | Q(last_error__startswith='PERMANENT:')))
    qs = (TelegramNotification.objects.filter(Q(is_sent=False) | failed_q).select_related('user')
          .annotate(_failed=Case(When(failed_q, then=Value(True)), default=Value(False),
                                 output_field=BooleanField()))
          .order_by('-_failed', '-created_at', '-pk')[:_limit(limit)])
    items = []
    for n in qs:
        if n.is_sent:
            state = 'permanent' if n.last_error.startswith('PERMANENT:') else 'failed'
        else:
            state = 'retrying' if n.retry_count > 0 else 'pending'
        items.append({
            'id': n.pk, 'user': n.user.username, 'type': n.notification_type, 'state': state,
            'retry_count': n.retry_count, 'created_at': _iso(n.created_at), 'sent_at': _iso(n.sent_at),
            'untrusted': {'title': scrub_secrets(n.title), 'message': scrub_secrets(n.message),
                          'last_error': scrub_secrets(n.last_error)},
        })
    return {'notifications': items}


@tool('contract_violations',
      "Нарушения контрактов чеков (по умолчанию неразобранные). Сообщение и контекст — в untrusted.",
      {'type': 'object', 'properties': {
          'limit': {'type': 'integer', 'description': "1..50, по умолчанию 20"},
          'unresolved_only': {'type': 'boolean', 'description': "по умолчанию true"}}})
def contract_violations(ctx, limit=20, unresolved_only=True):
    from myprofile.models import ContractViolation
    qs = ContractViolation.objects.all()
    if unresolved_only:
        qs = qs.filter(resolved=False)
    return {'violations': [{
        'id': v.pk, 'function': v.function, 'contract': v.contract, 'severity': v.severity,
        'resolved': v.resolved, 'created_at': _iso(v.created_at),
        'untrusted': {'message': scrub_secrets(v.message), 'context': mask_arguments(v.context)},
    } for v in qs.order_by('-created_at')[:_limit(limit)]]}


@tool('get_fix_request',
      "Статус запроса на исправление; нормализует статусы (пишет в БД): pending после срока окна «Стоп» становится go.",
      {'type': 'object', 'properties': {'id': {'type': 'integer'}}, 'required': ['id']})
def get_fix_request(ctx, id):
    fixes.normalize()
    fix = FixRequest.objects.filter(pk=id).first()
    if fix is None:
        raise ToolError("Запрос не найден")
    return {
        'id': fix.pk, 'status': fix.status, 'informational': fix.informational,
        'failure_kind': fix.failure_kind, 'pr_url': fix.pr_url, 'version': fix.version,
        'created_at': _iso(fix.created_at), 'deadline_at': _iso(fix.deadline_at),
        'stopped_at': _iso(fix.stopped_at), 'stopped_by': fix.stopped_by,
        'error_ids': list(fix.errors.values_list('pk', flat=True)),
        'untrusted': {'result_note': scrub_secrets(fix.result_note)},
    }
