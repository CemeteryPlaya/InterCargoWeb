from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from ops.masking import scrub_secrets
from ops.mcp.registry import ToolError, tool
from ops import alerts, fixes
from ops.autofix_limits import REPORTS_PER_DAY, almaty_day_start
from ops.models import ErrorEvent, McpCallLog
from payments import providers, services
from payments.models import EpayPayment
from tgbot.models import TelegramNotification

FAILED_RETRY_COUNT = 5
MAX_SINCE_HOURS = 72
MAX_IDS = 100
MAX_RESET = 200


@tool('sync_payment',
      "Сверить онлайн-платёж с банком через штатный сервис (статус меняет сам сервис). "
      "Укажите только одно: invoice_id или receipt_number (берётся самый свежий платёж чека).",
      {'type': 'object', 'properties': {
          'invoice_id': {'type': 'string'},
          'receipt_number': {'type': 'string'},
      }}, action=True)
def sync_payment_tool(ctx, invoice_id=None, receipt_number=None):
    if invoice_id and receipt_number:
        raise ToolError("Укажите только одно: invoice_id или receipt_number")
    if invoice_id:
        if len(invoice_id) > 50:
            raise ToolError("invoice_id слишком длинный")
        payment = EpayPayment.objects.filter(invoice_id=invoice_id).first()
    elif receipt_number:
        if len(receipt_number) > 50:
            raise ToolError("receipt_number слишком длинный")
        payment = EpayPayment.objects.filter(receipt_number=receipt_number).order_by('-created_at', '-pk').first()
    else:
        raise ToolError("Нужен invoice_id или receipt_number")
    if payment is None:
        raise ToolError("Платёж не найден")
    if not providers.is_enabled(payment.provider):
        raise ToolError("Платёж не сверен: эквайринг выключен для этого провайдера")
    status_before = payment.status
    try:
        payment = services.sync_payment(payment)
    except services.EpayError as exc:
        raise ToolError("Ответ банка: " + scrub_secrets(str(exc))[:300]) from exc
    return {
        'invoice_id': payment.invoice_id,
        'status_before': status_before,
        'status_after': payment.status,
        'untrusted': {'bank_status': scrub_secrets(str(payment.bank_status or ''))[:300]},
    }


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


@tool('retry_telegram_notifications',
      "Повторить упавшие уведомления Telegram: строки с пометкой FAILED: (исчерпаны попытки) и "
      "неотправленные с retry_count >= 5; PERMANENT (бот заблокирован) не трогаются. "
      "ids (до 100, не пустой) или, если ids не передан, период since_hours (1..72, по умолчанию 24). Максимум 200 за вызов.",
      {'type': 'object', 'properties': {
          'ids': {'type': 'array', 'items': {'type': 'integer'}},
          'since_hours': {'type': 'integer', 'description': "1..72, по умолчанию 24"},
      }}, action=True)
def retry_telegram_notifications(ctx, ids=None, since_hours=24):
    if not _is_int(since_hours) or not 1 <= since_hours <= MAX_SINCE_HOURS:
        raise ToolError(f"since_hours должен быть целым от 1 до {MAX_SINCE_HOURS}")
    if ids is not None:
        if isinstance(ids, list) and not ids:
            raise ToolError("пустой список ids")
        if not isinstance(ids, list) or len(ids) > MAX_IDS or not all(_is_int(i) for i in ids):
            raise ToolError(f"ids должен быть списком до {MAX_IDS} целых чисел")
    failed = Q(is_sent=True, last_error__startswith='FAILED:') | Q(
        is_sent=False, retry_count__gte=FAILED_RETRY_COUNT)
    qs = TelegramNotification.objects.filter(failed)
    if ids:
        qs = qs.filter(pk__in=ids)
    else:
        qs = qs.filter(created_at__gte=timezone.now() - timedelta(hours=since_hours))
    matched = list(qs.order_by('created_at', 'pk').values_list('pk', flat=True)[:MAX_RESET + 1])
    skipped_extra = len(matched) > MAX_RESET
    matched = matched[:MAX_RESET]
    reset = TelegramNotification.objects.filter(failed, pk__in=matched).update(
        is_sent=False, sent_at=None, retry_count=0, last_error='')
    skipped = 0
    if skipped_extra:
        skipped = qs.exclude(pk__in=matched).count()
    return {'reset': reset, 'skipped': skipped}


@tool('resolve_error',
      "Пометить группу ошибок решённой (повторный вызов время не меняет).",
      {'type': 'object', 'properties': {'id': {'type': 'integer'}}, 'required': ['id']},
      action=True)
def resolve_error(ctx, id):
    if not _is_int(id) or id < 1:
        raise ToolError("id должен быть положительным целым")
    event = ErrorEvent.objects.filter(pk=id).first()
    if event is None:
        raise ToolError("Ошибка не найдена")
    if event.resolved_at is None:
        ErrorEvent.objects.filter(pk=id, resolved_at__isnull=True).update(resolved_at=timezone.now())
        event.refresh_from_db()
    return {'id': event.pk, 'resolved_at': event.resolved_at.isoformat()}


def _int_list(value, name, lo, hi):
    if not isinstance(value, list) or not lo <= len(value) <= hi \
            or not all(_is_int(i) and i > 0 for i in value):
        raise ToolError(f"{name} должен быть списком из {lo}..{hi} положительных целых")
    return value


@tool('notify_owner_plan',
      "Отправить владельцу план исправления с кнопкой «Стоп». wait=true — окно 10 минут; "
      "wait=false — информационный план (слияние делает владелец). Один активный план, до 3 за сутки.",
      {'type': 'object', 'properties': {
          'error_ids': {'type': 'array', 'items': {'type': 'integer'}, 'description': "1..5 id групп ошибок"},
          'summary': {'type': 'string'}, 'plan': {'type': 'string'},
          'version': {'type': 'string', 'description': "например 1.7.1"},
          'risky_notifications': {'type': 'boolean'},
          'pr_url': {'type': 'string', 'description': "https://github.com/CemeteryPlaya/InterCargoWeb/pull/N"},
          'wait': {'type': 'boolean', 'description': "по умолчанию true"},
      }, 'required': ['error_ids', 'summary', 'plan', 'version', 'risky_notifications', 'pr_url']},
      action=True)
def notify_owner_plan(ctx, error_ids, summary, plan, version, risky_notifications, pr_url, wait=True):
    _int_list(error_ids, 'error_ids', 1, 5)
    try:
        fix = fixes.create_plan(ctx.token, error_ids, summary, plan, version,
                                risky_notifications, pr_url, wait=wait)
    except fixes.PlanRefused as exc:
        raise ToolError(str(exc)) from exc
    return {'id': fix.pk, 'status': fix.status, 'informational': fix.informational,
            'deadline_at': fix.deadline_at.isoformat() if fix.deadline_at else None}


REPORT_STATUSES = ('merged', 'pr_only', 'closed', 'failed', 'skipped')


@tool('report_fix_result',
      "Итог исправления: status merged, pr_only, closed, failed или skipped; допустимые переходы проверяются.",
      {'type': 'object', 'properties': {
          'id': {'type': 'integer'}, 'status': {'type': 'string'}, 'note': {'type': 'string'},
      }, 'required': ['id', 'status']}, action=True)
def report_fix_result(ctx, id, status, note=''):
    if status not in REPORT_STATUSES:
        raise ToolError("status: " + ', '.join(REPORT_STATUSES))
    fixes.normalize()
    try:
        fix = fixes.transition(id, status, note)
    except fixes.TransitionError as exc:
        raise ToolError(str(exc)) from exc
    alerts.send_owner(fixes.status_text(fix))
    return {'id': fix.pk, 'status': fix.status}


MAX_REPORT_LEN = 3500


@tool('send_report',
      "Итоговый отчёт ночи владельцу (до 3500 символов, не больше 2 раз за сутки на ключ).",
      {'type': 'object', 'properties': {'text': {'type': 'string'}}, 'required': ['text']},
      action=True)
def send_report(ctx, text):
    text = (text or '').strip()
    if not text or len(text) > MAX_REPORT_LEN:
        raise ToolError(f"text: от 1 до {MAX_REPORT_LEN} символов")
    # Считаем все вызовы за сутки, включая текущий (view резервирует строку журнала до вызова)
    # и незавершённые: так параллельные вызовы не проскакивают лимит.
    done = McpCallLog.objects.filter(
        token=ctx.token, tool='send_report',
        created_at__gte=almaty_day_start(timezone.now())).count()
    if done > REPORTS_PER_DAY:
        raise ToolError("Лимит отчётов на сутки исчерпан")
    sent = alerts.send_owner(fixes.clip_escaped(text, alerts.MAX_LEN))
    if not sent:
        raise ToolError("Отчёт не доставлен")
    return {'delivered': len(sent)}
