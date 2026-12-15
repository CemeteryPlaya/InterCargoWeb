"""Константы и границы суток для ночного автоматического разбора ошибок."""
import datetime
from zoneinfo import ZoneInfo

ALMATY = ZoneInfo('Asia/Almaty')

PLANS_PER_DAY = 3
PLAN_WINDOW_MIN = 10
GO_ABANDON_HOURS = 6
IGNORES_PER_DAY = 10
IGNORE_DEFAULT_DAYS = 30
IGNORE_MAX_DAYS = 90
IGNORE_BURST_MIN = 100
IGNORE_BURST_FACTOR = 10
PAUSE_MIN_MIN = 5
PAUSE_MAX_MIN = 120
PAUSES_PER_DAY = 2
PAUSE_TOTAL_MIN_PER_DAY = 180
HOLD_THRESHOLD_RECIPIENTS = 50
HOLD_DECISION_HOURS = 12
HELD_EXPIRY_ACTION = 'drop'
PAUSE_WINDOW_SLACK_MIN = 1
REPORTS_PER_DAY = 2
ARRIVAL_ACTIVE_MIN = 30

ROUTINE_TOOLS = (
    'site_health', 'list_errors', 'get_error', 'read_log',
    'get_fix_request', 'ignore_error', 'notify_owner_plan', 'report_fix_result',
    'pause_notifications', 'resume_notifications', 'resolve_error', 'send_report',
)


def almaty_day_start(now):
    """Полночь календарных суток Asia/Almaty, в которые попадает `now` (aware datetime)."""
    local = now.astimezone(ALMATY)
    midnight = datetime.datetime.combine(local.date(), datetime.time.min, tzinfo=ALMATY)
    return midnight
