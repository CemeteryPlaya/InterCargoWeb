"""Группировка ERROR-записей лога в ErrorEvent и решение о тревоге."""
import hashlib
import logging
import os
import re
import sys
import traceback as tb_mod
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.db import IntegrityError
from django.db.models import F, Q
from django.utils import timezone

from ops.masking import scrub_secrets
from ops.models import ErrorEvent

ALERT_INTERVAL = timedelta(hours=6)

_QUOTED = re.compile(r"""'[^']{0,300}'|"[^"]{0,300}"|\([^)]{0,300}\)""")
_HEX = re.compile(r'[0-9a-fA-F]{8,}')
_DIGITS = re.compile(r'\d+')


def current_process(argv=None):
    argv = sys.argv if argv is None else argv
    joined = ' '.join(str(a) for a in argv)
    if 'qcluster' in joined:
        return ErrorEvent.PROCESS_QCLUSTER
    if 'run_bot' in joined:
        return ErrorEvent.PROCESS_BOT
    if 'gunicorn' in joined or 'runserver' in joined:
        return ErrorEvent.PROCESS_WEB
    return ErrorEvent.PROCESS_OTHER


def _relative(filename):
    """Путь относительно BASE_DIR с '/', либо None, если файл вне проекта/в .venv/site-packages."""
    try:
        base = Path(settings.BASE_DIR).resolve()
        rel = Path(filename).resolve().relative_to(base)
    except (ValueError, OSError):
        return None
    parts = rel.parts
    if parts and parts[0] == '.venv':
        return None
    if 'site-packages' in parts or 'dist-packages' in parts:
        return None
    return '/'.join(parts)


def _location(record):
    exc_info = record.exc_info
    if exc_info and exc_info[2] is not None:
        frames = tb_mod.extract_tb(exc_info[2])
        for frame in reversed(frames):
            rel = _relative(frame.filename)
            if rel:
                return f'{rel}:{frame.lineno}'
        if frames:
            return f'{os.path.basename(frames[-1].filename)}:{frames[-1].lineno}'
    rel = _relative(record.pathname)
    return f'{rel or os.path.basename(record.pathname)}:{record.lineno}'


def payload_from_record(record):
    exc_info = record.exc_info
    exc_type = ''
    trace = ''
    if exc_info and exc_info[0] is not None:
        exc_type = exc_info[0].__name__
        trace = logging.Formatter().formatException(exc_info)
    message = (record.getMessage() or '').strip().split('\n', 1)[0]
    request = getattr(record, 'request', None)
    path = ''
    if request is not None:
        path = str(getattr(request, 'path', '') or '')[:500]
    return {
        'logger': record.name[:200],
        'level': record.levelname,
        'exc_type': exc_type[:200],
        'message': scrub_secrets(message)[:500],
        'location': _location(record)[:300],
        'path': path,
        'traceback': scrub_secrets(trace)[:20000],
        'process': current_process(),
    }


def _normalize(message):
    message = _QUOTED.sub('#', message or '')
    message = _HEX.sub('#', message)
    return _DIGITS.sub('#', message)


def fingerprint(payload):
    if payload.get('exc_type'):
        key = f"{payload['logger']}|{payload['exc_type']}|{payload.get('location', '')}"
    else:
        key = f"{payload['logger']}|{_normalize(payload.get('message', ''))}"
    return hashlib.sha1(key.encode('utf-8', 'replace')).hexdigest()


def record(payload, now=None):
    """Учесть ошибку. Возвращает (event, нужна_ли_тревога)."""
    now = now or timezone.now()
    fp = fingerprint(payload)
    fields = {k: payload.get(k, '') for k in (
        'logger', 'level', 'exc_type', 'message', 'location', 'path', 'traceback')}
    fields['process'] = payload.get('process') or ErrorEvent.PROCESS_OTHER
    defaults = dict(fields, count=1, count_at_last_alert=1, first_seen=now,
                    last_seen=now, last_alert_at=now)
    try:
        event, created = ErrorEvent.objects.get_or_create(fingerprint=fp, defaults=defaults)
    except IntegrityError:
        event, created = ErrorEvent.objects.get(fingerprint=fp), False
    if created:
        event.repeats = 0
        return event, True

    ErrorEvent.objects.filter(pk=event.pk).update(
        count=F('count') + 1, last_seen=now,
        traceback=fields['traceback'], message=fields['message'])
    event.refresh_from_db()
    repeats = event.count - event.count_at_last_alert
    alerted = ErrorEvent.objects.filter(pk=event.pk).filter(
        Q(last_alert_at__isnull=True) | Q(last_alert_at__lt=now - ALERT_INTERVAL)
        | Q(resolved_at__isnull=False)
    ).update(last_alert_at=now, resolved_at=None, count_at_last_alert=F('count')) == 1
    event.repeats = repeats
    return event, alerted
