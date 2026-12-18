"""Тревоги о новых группах ошибок: прямой вызов Telegram Bot API."""
import html
import json
import sys
import threading
import time
import urllib.parse
import urllib.request

from django.conf import settings
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils.translation import gettext as _

from ops.masking import scrub_secrets
from register.models import UserProfile

MAX_LEN = 3500
MAX_ALERTS_PER_HOUR = 20
DB_DOWN_INTERVAL = 15 * 60

_rate_lock = threading.Lock()
_sent_times = []
_suppressed = 0
_db_down_last = 0.0


def _bot_username():
    return (getattr(settings, 'TELEGRAM_BOT_USERNAME', '') or '').lstrip('@').lower()


def recipients():
    """Активные главные администраторы с активным Telegram, привязанным к боту сайта."""
    current_bot = _bot_username()
    users = (get_user_model().objects
             .filter(is_active=True, userprofile__role=UserProfile.ROLE_MAIN_ADMIN,
                     telegram_profile__is_active=True)
             .select_related('telegram_profile').order_by('id'))
    result = []
    seen = set()
    for user in users:
        tp = user.telegram_profile
        if not tp.telegram_chat_id or tp.telegram_chat_id in seen:
            continue
        linked = (tp.linked_bot_username or '').lstrip('@').lower()
        if current_bot and linked and linked != current_bot:
            continue
        seen.add(tp.telegram_chat_id)
        result.append(user)
    return result


def extra_chat_ids():
    raw = getattr(settings, 'OPS_ALERT_CHAT_IDS', '') or ''
    ids = []
    for part in str(raw).split(','):
        part = part.strip()
        try:
            ids.append(int(part))
        except ValueError:
            continue
    return ids


def _clip(value, limit):
    value = scrub_secrets(str(value or ''))
    return value if len(value) <= limit else value[:limit] + '…'


def _process_name(code):
    from ops.models import ErrorEvent
    return str(dict(ErrorEvent.PROCESS_CHOICES).get(code, code))


def format_alert(event):
    """Текст тревоги: бюджет считается по простому тексту до экранирования,
    строка со ссылкой на админку сохраняется всегда, итог <= MAX_LEN."""
    repeats = getattr(event, 'repeats', 0)
    suppressed = getattr(event, 'suppressed', 0)
    url = settings.CANONICAL_SITE_URL + reverse('admin:ops_errorevent_change', args=[event.id])
    e = html.escape
    head = ['<b>' + e(_("Ошибка на сайте")) + '</b>',
            e(_clip(event.exc_type or event.logger, 100))]
    tail = []
    if event.location:
        tail.append(e(_("Место: %(v)s") % {'v': _clip(event.location, 150)}))
    if event.path:
        tail.append(e(_("URL: %(v)s") % {'v': _clip(event.path, 150)}))
    tail.append(e(_("Процесс: %(p)s, повторов: %(c)s") % {
        'p': _process_name(event.process), 'c': event.count}))
    if repeats:
        tail.append(e(_("С прошлой тревоги: %(r)s") % {'r': repeats}))
    if suppressed:
        tail.append(e(_("ещё %(n)s тревог подавлено") % {'n': suppressed}))
    tail.append(e(url))
    fixed = len('\n'.join(head + tail)) + 1
    room = MAX_LEN - fixed
    msg = scrub_secrets(str(event.message or ''))
    n = min(len(msg), 1000)
    while n > 0 and len(e(msg[:n] + ('…' if n < len(msg) else ''))) > room:
        n = n * 3 // 4
    lines = head + ([e(msg[:n] + ('…' if n < len(msg) else ''))] if n > 0 else []) + tail
    return '\n'.join(lines)


def _bot_api_send(chat_id, text, reply_markup=None, method='sendMessage', message_id=None):
    """Прямой вызов Bot API. -> message_id (int) или True при успехе, иначе None/False."""
    try:
        token = getattr(settings, 'TELEGRAM_BOT_TOKEN', '') or ''
        if not token:
            return False
        fields = {
            'chat_id': chat_id, 'text': text, 'parse_mode': 'HTML',
            'disable_web_page_preview': 'true',
        }
        if reply_markup is not None:
            fields['reply_markup'] = json.dumps(reply_markup, ensure_ascii=False)
        if method == 'editMessageText':
            fields['message_id'] = message_id
        data = urllib.parse.urlencode(fields).encode()
        req = urllib.request.Request(f'https://api.telegram.org/bot{token}/{method}', data=data)
        with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
            body = json.loads(resp.read().decode('utf-8', 'replace'))
        if not body.get('ok'):
            return False
        result = body.get('result')
        mid = result.get('message_id') if isinstance(result, dict) else None
        return mid if isinstance(mid, int) and not isinstance(mid, bool) else True
    except Exception as exc:
        print(f'ops.alerts: telegram send failed: {type(exc).__name__}', file=sys.stderr)
        return False


def _owner_chat_ids():
    ids = []
    for user in recipients():
        ids.append(user.telegram_profile.telegram_chat_id)
    ids.extend(extra_chat_ids())
    seen = set()
    result = []
    for chat_id in ids:
        if chat_id in seen:
            continue
        seen.add(chat_id)
        result.append(chat_id)
    return result


def send_owner(text, reply_markup=None):
    """Сообщение владельцу напрямую (без лимита тревог и без очереди бота).
    -> [[chat_id, message_id], ...] только по доставленным."""
    sent = []
    for chat_id in _owner_chat_ids():
        mid = _bot_api_send(chat_id, text, reply_markup=reply_markup)
        if isinstance(mid, int) and not isinstance(mid, bool):
            sent.append([chat_id, mid])
    return sent


def edit_owner_messages(messages, text, reply_markup=None):
    """Правит ранее отправленные копии; без reply_markup кнопки убираются. -> число правок."""
    done = 0
    for item in messages or []:
        try:
            chat_id, mid = item
        except (TypeError, ValueError):
            continue
        if _bot_api_send(chat_id, text, reply_markup=reply_markup,
                         method='editMessageText', message_id=mid):
            done += 1
    return done


def _fallback(user, event, text):
    from tgbot.models import TelegramNotification
    TelegramNotification.objects.create(
        user=user,
        title=html.escape(_clip(_("Ошибка на сайте: %(t)s") % {'t': event.exc_type or event.logger}, 200)),
        message=text,  # text уже безопасный HTML
        notification_type=TelegramNotification.NotificationType.ALERT,
    )


def _allow_send(now=None):
    """Лимит: не больше MAX_ALERTS_PER_HOUR отправок в час на процесс. -> (разрешено, подавлено_до_этого)."""
    global _suppressed
    now = time.monotonic() if now is None else now
    with _rate_lock:
        _sent_times[:] = [t for t in _sent_times if now - t < 3600]
        if len(_sent_times) >= MAX_ALERTS_PER_HOUR:
            _suppressed += 1
            return False, 0
        _sent_times.append(now)
        suppressed, _suppressed = _suppressed, 0
        return True, suppressed


def send_alert(event):
    allowed, suppressed = _allow_send()
    if not allowed:
        return
    event.suppressed = suppressed
    text = format_alert(event)
    has_token = bool(getattr(settings, 'TELEGRAM_BOT_TOKEN', ''))
    sent = set()
    for user in recipients():
        chat_id = user.telegram_profile.telegram_chat_id
        sent.add(chat_id)
        if has_token and _bot_api_send(chat_id, text):
            continue
        try:
            _fallback(user, event, text)
        except Exception as exc:
            print(f'ops.alerts: fallback failed: {type(exc).__name__}', file=sys.stderr)
    for chat_id in extra_chat_ids():
        if chat_id in sent:
            continue
        sent.add(chat_id)
        if not (has_token and _bot_api_send(chat_id, text)):
            print(f'ops.alerts: extra chat {chat_id} not delivered', file=sys.stderr)


def send_db_down_alert(exc_type, process):
    """Прямая тревога без БД — только в OPS_ALERT_CHAT_IDS, раз в 15 минут на процесс."""
    global _db_down_last
    now = time.monotonic()
    with _rate_lock:
        if _db_down_last and now - _db_down_last < DB_DOWN_INTERVAL:
            return
        _db_down_last = now
    text = html.escape(
        _("Ошибка базы данных (%(t)s)") % {'t': str(exc_type)[:100]}
        + f' ({_process_name(process)})')
    for chat_id in extra_chat_ids():
        _bot_api_send(chat_id, text)
