"""Инструменты паузы уведомлений (спека 5.3, 5.4)."""
from ops import notifications_pause as np
from ops.autofix_limits import (
    HOLD_DECISION_HOURS, HOLD_THRESHOLD_RECIPIENTS, PAUSE_MAX_MIN, PAUSE_MIN_MIN,
    PAUSE_TOTAL_MIN_PER_DAY, PAUSES_PER_DAY,
)
from ops.mcp.registry import ToolError, tool
from ops.models import NotificationPause


def _iso(value):
    return value.isoformat() if value else None


@tool('pause_notifications',
      f"Пауза уведомлений клиентам (Telegram и push; тревоги идут всегда) на minutes "
      f"{PAUSE_MIN_MIN}..{PAUSE_MAX_MIN}. Повторный вызов при активной паузе продлевает её в пределах "
      f"{PAUSE_MAX_MIN} мин от начала. Не больше {PAUSES_PER_DAY} пауз и {PAUSE_TOTAL_MIN_PER_DAY} мин "
      f"за сутки (Asia/Almaty). По сроку пауза снимается сама.",
      {'type': 'object', 'properties': {
          'minutes': {'type': 'integer', 'description': f"{PAUSE_MIN_MIN}..{PAUSE_MAX_MIN}"},
          'reason': {'type': 'string', 'description': f"1..{np.MAX_REASON} символов"},
          'sha': {'type': 'string', 'description': "коммит выката (7–40 hex), необязательно"},
      }, 'required': ['minutes', 'reason']}, action=True)
def pause_notifications(ctx, minutes, reason, sha=''):
    try:
        pause = np.start_or_extend(ctx.token, minutes, reason, sha=sha)
    except np.PauseRefused as exc:
        raise ToolError(str(exc)) from exc
    return {'id': pause.pk, 'started_at': _iso(pause.started_at), 'until': _iso(pause.until),
            'sha': pause.sha}


@tool('resume_notifications',
      f"Снять активную паузу уведомлений. Если в очереди окна паузы больше "
      f"{HOLD_THRESHOLD_RECIPIENTS} получателей — уведомления удерживаются (outcome=held) до решения "
      f"владельца (без решения за {HOLD_DECISION_HOURS} ч — удаляются; если вопрос владельцу "
      f"не доставлен — отправляются).",
      {'type': 'object', 'properties': {}}, action=True)
def resume_notifications(ctx):
    pause = NotificationPause.objects.filter(ended_at__isnull=True).first()
    if pause is None:
        raise ToolError("Активной паузы нет")
    pause = np.end_pause(pause, 'resume')
    return {'id': pause.pk, 'outcome': pause.outcome, 'held_recipients': pause.held_recipients}
