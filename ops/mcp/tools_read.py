from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.core.checks import run_checks
from django.db.models import F
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django_q.models import Failure, Schedule, Success

from ops.masking import scrub_secrets
from ops.mcp.registry import ToolError, tool
from ops.models import ErrorEvent

MAX_ERRORS = 50
MAX_LOG_LINES = 500
LOG_BLOCK = 64 * 1024
LOG_SCAN_LIMIT = 16 * 1024 * 1024
LOG_LINE_LIMIT = 2000


def _iso(value):
    return value.isoformat() if value else None


def _health_checks():
    try:
        found = run_checks()
    except Exception as exc:
        return f"Не удалось выполнить проверки: {type(exc).__name__}"
    return [{'id': c.id, 'msg': c.msg} for c in found if c.level >= 30]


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
      "Состояние сайта: версия, проверки Django, фоновые задачи, бот, число открытых ошибок за сутки, платёжные провайдеры.",
      {'type': 'object', 'properties': {}})
def site_health(ctx):
    since = timezone.now() - timedelta(hours=24)
    return {
        'version': settings.APP_VERSION,
        'debug': bool(settings.DEBUG),
        'checks': _health_checks(),
        'qcluster': _qcluster(),
        'bot': _bot(),
        'open_errors_24h': ErrorEvent.objects.filter(resolved_at__isnull=True, last_seen__gte=since).count(),
        'payments': _payments(),
    }


def _error_item(e):
    return {
        'id': e.pk, 'fingerprint': e.fingerprint, 'process': e.process, 'logger': e.logger,
        'level': e.level, 'exc_type': e.exc_type, 'location': e.location, 'count': e.count,
        'first_seen': _iso(e.first_seen), 'last_seen': _iso(e.last_seen),
        'resolved_at': _iso(e.resolved_at), 'last_alert_at': _iso(e.last_alert_at),
        'untrusted': {'message': e.message, 'path': e.path},
    }


@tool('list_errors',
      "Список групп ошибок сайта (по умолчанию открытые). Тексты ошибок лежат в untrusted.",
      {'type': 'object', 'properties': {
          'status': {'type': 'string', 'description': "open (по умолчанию), resolved или all"},
          'since': {'type': 'string', 'description': "ISO-время: только группы с last_seen не раньше"},
          'limit': {'type': 'integer', 'description': "1..50, по умолчанию 20"},
      }})
def list_errors(ctx, status='open', since=None, limit=20):
    qs = ErrorEvent.objects.all()
    if status == 'open':
        qs = qs.filter(resolved_at__isnull=True)
    elif status == 'resolved':
        qs = qs.filter(resolved_at__isnull=False)
    elif status != 'all':
        raise ToolError("status: open, resolved или all")
    if since:
        try:
            dt = parse_datetime(since)
        except ValueError:
            dt = None
        if dt is None:
            raise ToolError("since: ожидается ISO-время, например 2026-12-15T10:00:00+05:00")
        if timezone.is_naive(dt):
            dt = timezone.make_aware(dt)
        qs = qs.filter(last_seen__gte=dt)
    limit = max(1, min(limit, MAX_ERRORS))
    qs = qs.order_by(F('last_alert_at').desc(nulls_last=True), '-last_seen')[:limit]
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
    item['untrusted']['traceback'] = e.traceback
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
    level_token = f" {level.upper()} " if level else None
    needle = contains.lower() if contains else None

    def accept(line):
        if level_token and level_token not in line:
            return False
        return not needle or needle in line.lower()

    path = Path(settings.LOG_DIR) / 'django.log'
    try:
        found = _tail_lines(path, want, accept)
    except OSError:
        found = []
    return {'untrusted': {'lines': [scrub_secrets(line[:LOG_LINE_LIMIT]) for line in found]}}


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
