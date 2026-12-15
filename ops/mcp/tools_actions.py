from datetime import timedelta

from django.utils import timezone

from ops.mcp.registry import ToolError, tool
from ops.models import ErrorEvent
from payments import providers, services
from payments.models import EpayPayment
from tgbot.models import TelegramNotification

FAILED_RETRY_COUNT = 5


@tool('sync_payment',
      "Сверить онлайн-платёж с банком через штатный сервис (статус меняет сам сервис). "
      "Укажите invoice_id или receipt_number (берётся самый свежий платёж чека).",
      {'type': 'object', 'properties': {
          'invoice_id': {'type': 'string'},
          'receipt_number': {'type': 'string'},
      }}, action=True)
def sync_payment_tool(ctx, invoice_id=None, receipt_number=None):
    if invoice_id:
        payment = EpayPayment.objects.filter(invoice_id=invoice_id).first()
    elif receipt_number:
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
        raise ToolError(f"Ошибка банка: {exc}") from exc
    return {
        'invoice_id': payment.invoice_id,
        'status_before': status_before,
        'status_after': payment.status,
        'bank_status': payment.bank_status,
    }



@tool('retry_telegram_notifications',
      "Сбросить счётчик попыток неотправленных уведомлений Telegram, чтобы бот отправил их снова. "
      "Без ids — все упавшие (retry_count >= 5) за since_hours (по умолчанию 24).",
      {'type': 'object', 'properties': {
          'ids': {'type': 'array', 'items': {'type': 'integer'}},
          'since_hours': {'type': 'integer', 'description': "по умолчанию 24"},
      }}, action=True)
def retry_telegram_notifications(ctx, ids=None, since_hours=24):
    qs = TelegramNotification.objects.filter(is_sent=False)
    if ids:
        qs = qs.filter(pk__in=ids)
    else:
        try:
            hours = max(1, int(since_hours))
        except (TypeError, ValueError):
            hours = 24
        qs = qs.filter(retry_count__gte=FAILED_RETRY_COUNT,
                       created_at__gte=timezone.now() - timedelta(hours=hours))
    return {'reset': qs.update(retry_count=0, last_error='')}


@tool('resolve_error',
      "Пометить группу ошибок решённой (повторный вызов время не меняет).",
      {'type': 'object', 'properties': {'id': {'type': 'integer'}}, 'required': ['id']},
      action=True)
def resolve_error(ctx, id):
    event = ErrorEvent.objects.filter(pk=id).first()
    if event is None:
        raise ToolError("Ошибка не найдена")
    if event.resolved_at is None:
        ErrorEvent.objects.filter(pk=id, resolved_at__isnull=True).update(resolved_at=timezone.now())
        event.refresh_from_db()
    return {'id': event.pk, 'resolved_at': event.resolved_at.isoformat()}
