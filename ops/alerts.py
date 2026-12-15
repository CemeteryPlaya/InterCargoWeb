"""Тревоги о новых группах ошибок: прямой вызов Telegram Bot API."""
import html
import json
import sys
import urllib.parse
import urllib.request

from django.conf import settings
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils.translation import gettext as _

from ops.masking import scrub_secrets
from register.models import UserProfile

MAX_LEN = 3500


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
    for user in users:
        tp = user.telegram_profile
        if not tp.telegram_chat_id:
            continue
        linked = (tp.linked_bot_username or '').lstrip('@').lower()
        if current_bot and linked and linked != current_bot:
            continue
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


def format_alert(event):
    repeats = getattr(event, 'repeats', 0)
    url = settings.CANONICAL_SITE_URL + reverse('admin:ops_errorevent_change', args=[event.id])
    e = html.escape
    lines = [
        '<b>' + e(_("Ошибка на сайте")) + '</b>',
        e(_clip(event.exc_type or event.logger, 200)),
        e(_clip(event.message, 1000)),
    ]
    if event.location:
        lines.append(e(_("Место: %(v)s") % {'v': _clip(event.location, 300)}))
    if event.path:
        lines.append(e(_("URL: %(v)s") % {'v': _clip(event.path, 300)}))
    lines.append(e(_("Процесс: %(p)s, повторов: %(c)s") % {'p': event.process, 'c': event.count}))
    if repeats:
        lines.append(e(_("С прошлой тревоги: %(r)s") % {'r': repeats}))
    lines.append(e(url))
    text = '\n'.join(lines)
    return text[:MAX_LEN]


def _bot_api_send(chat_id, text):
    try:
        token = getattr(settings, 'TELEGRAM_BOT_TOKEN', '') or ''
        if not token:
            return False
        data = urllib.parse.urlencode({
            'chat_id': chat_id, 'text': text, 'parse_mode': 'HTML',
            'disable_web_page_preview': 'true',
        }).encode()
        req = urllib.request.Request(f'https://api.telegram.org/bot{token}/sendMessage', data=data)
        with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
            body = json.loads(resp.read().decode('utf-8', 'replace'))
        return bool(body.get('ok'))
    except Exception as exc:
        print(f'ops.alerts: telegram send failed: {type(exc).__name__}', file=sys.stderr)
        return False


def _fallback(user, event, text):
    from tgbot.models import TelegramNotification
    TelegramNotification.objects.create(
        user=user,
        title=html.escape(_clip(_("Ошибка на сайте: %(t)s") % {'t': event.exc_type or event.logger}, 200)),
        message=html.escape(text),
        notification_type=TelegramNotification.NotificationType.ALERT,
    )


def send_alert(event):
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
