from datetime import timedelta

from django.utils import timezone

from ops.models import ErrorEvent, McpCallLog


def prune_old_records(days=90):
    """Удаляет журнал вызовов MCP и решённые ошибки старше `days` дней. Открытые не трогает."""
    cutoff = timezone.now() - timedelta(days=days)
    calls = McpCallLog.objects.filter(created_at__lt=cutoff).delete()[0]
    errors = ErrorEvent.objects.filter(resolved_at__lt=cutoff).delete()[0]
    return {'calls': calls, 'errors': errors}
