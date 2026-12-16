"""Инструменты игнорирования групп ошибок (спека R5)."""
from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from ops.autofix_limits import (
    IGNORE_DEFAULT_DAYS, IGNORE_MAX_DAYS, IGNORES_PER_DAY, almaty_day_start,
)
from ops.masking import scrub_secrets
from ops.mcp.registry import ToolError, tool
from ops.models import ErrorEvent

MAX_REASON = 200


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


@tool('ignore_error',
      f"Игнорировать группу ошибок (тревоги не шлются): days 1..{IGNORE_MAX_DAYS}, по умолчанию "
      f"{IGNORE_DEFAULT_DAYS}; игнор снимается сам по сроку или при всплеске. "
      f"Не больше {IGNORES_PER_DAY} новых игноров за сутки (Asia/Almaty).",
      {'type': 'object', 'properties': {
          'id': {'type': 'integer'},
          'reason': {'type': 'string', 'description': f"1..{MAX_REASON} символов"},
          'days': {'type': 'integer', 'description': f"1..{IGNORE_MAX_DAYS}"},
      }, 'required': ['id', 'reason']}, action=True)
def ignore_error(ctx, id, reason, days=IGNORE_DEFAULT_DAYS):
    if not _is_int(id) or id < 1:
        raise ToolError("id должен быть положительным целым")
    if not _is_int(days) or not 1 <= days <= IGNORE_MAX_DAYS:
        raise ToolError(f"days должен быть целым от 1 до {IGNORE_MAX_DAYS}")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > MAX_REASON:
        raise ToolError(f"reason: непустая строка до {MAX_REASON} символов")
    reason = scrub_secrets(reason.strip())[:MAX_REASON]
    event = ErrorEvent.objects.filter(pk=id).first()
    if event is None:
        raise ToolError("Ошибка не найдена")
    now = timezone.now()
    # Истёкший, но ещё не снятый (record снимает его только при следующем событии) игнор — как
    # отсутствующий: ставится заново и считается новым игнором в лимите (ревью FINAL M5).
    if event.ignored_at is None or not event.is_ignored:
        if ErrorEvent.objects.filter(ignored_at__gte=almaty_day_start(now)).count() >= IGNORES_PER_DAY:
            raise ToolError(f"Лимит игноров за сутки исчерпан ({IGNORES_PER_DAY})")
        baseline = event.count / max(1, (now - event.first_seen).days)
        ErrorEvent.objects.filter(
            Q(ignored_at__isnull=True) | Q(ignored_until__lte=now), pk=id,
        ).update(
            ignored_at=now, ignored_until=now + timedelta(days=days), ignore_reason=reason,
            ignore_baseline=baseline, ignore_window_start=None, ignore_window_count=0)
        event.refresh_from_db()
    return {
        'id': event.pk,
        'ignored_at': event.ignored_at.isoformat() if event.ignored_at else None,
        'ignored_until': event.ignored_until.isoformat() if event.ignored_until else None,
    }
