import json
import logging
import re

import requests
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.conf import settings
from django.views.decorators.http import require_POST
from pywebpush import webpush, WebPushException

from myprofile.models import UserPushSubscription

logger = logging.getLogger(__name__)

PUSH_TIMEOUT = 10  # секунды: зависший push-сервис не должен держать всю очередь
# Push-сервисы браузеров: Chrome/Edge/Opera/Samsung (FCM), Firefox, Safari, Edge (WNS)
PUSH_HOSTS = frozenset({'fcm.googleapis.com', 'android.googleapis.com', 'jmt17.google.com'})
PUSH_HOST_SUFFIXES = ('.push.services.mozilla.com', '.push.apple.com', '.notify.windows.com')
_ENDPOINT_RE = re.compile(r'https://([a-z0-9-]+(?:\.[a-z0-9-]+)+)/[A-Za-z0-9._~:/?#\[\]@!$&\'()*+,;=%-]*')


def push_host(data):
    """Хост push-сервиса из данных подписки или None, если подписка непригодна.

    Подписку присылает браузер клиента, а запрос по её адресу делает наш сервер, поэтому
    адрес разрешён только у известных push-сервисов (иначе — SSRF), нужны и оба ключа.
    Формат строгий (без порта, логина, обратной косой черты и пробелов): разные
    разборщики URL не должны увидеть в адресе разные хосты."""
    if not isinstance(data, dict):
        return None
    endpoint, keys = data.get('endpoint'), data.get('keys')
    if not isinstance(endpoint, str) or not isinstance(keys, dict):
        return None
    if not all(isinstance(keys.get(k), str) and keys[k] for k in ('p256dh', 'auth')):
        return None
    match = _ENDPOINT_RE.fullmatch(endpoint)
    if match is None:
        return None
    host = match.group(1)
    if host in PUSH_HOSTS or host.endswith(PUSH_HOST_SUFFIXES):
        return host
    return None


def _push_session():
    """Сессия без перенаправлений: ответ push-сервиса не уводит запрос на другой адрес."""
    session = requests.Session()
    session.max_redirects = 0
    return session


@login_required
@require_POST
def save_push_subscription(request):
    """Сохраняет push-подписку браузера для текущего пользователя."""
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)

    if push_host(data) is None:
        # Новый push-сервис браузера увидим в логе и добавим в PUSH_HOSTS
        endpoint = data.get('endpoint') if isinstance(data, dict) else None
        logger.warning("Push subscription rejected: %r", str(endpoint)[:60])
        return JsonResponse({'status': 'error', 'message': 'Invalid subscription'}, status=400)

    UserPushSubscription.objects.update_or_create(
        user=request.user,
        defaults={'subscription_data': data}
    )
    return JsonResponse({'status': 'ok'})


def send_push(user, title, message, url='/'):
    """Отправляет browser push. Возвращает код результата:
    'sent' | 'skipped' (нет VAPID) | 'no_sub' | 'gone' (подписка умерла) | 'error' |
    'network' (push-сервис недоступен: DNS, обрыв, таймаут).
    Вызывается ТОЛЬКО из фонового воркера (myprofile/push_queue.py), не из вьюх.
    """
    vapid_settings = getattr(settings, 'WEBPUSH_SETTINGS', {})
    private_key = vapid_settings.get('VAPID_PRIVATE_KEY', '')
    admin_email = vapid_settings.get('VAPID_ADMIN_EMAIL', '')

    if not private_key:
        return 'skipped'

    try:
        sub = UserPushSubscription.objects.get(user=user)
    except UserPushSubscription.DoesNotExist:
        return 'no_sub'

    try:
        webpush(
            subscription_info=sub.subscription_data,
            data=json.dumps({"title": title, "body": message, "url": url}),
            vapid_private_key=private_key,
            vapid_claims={"sub": f"mailto:{admin_email}"},
            timeout=PUSH_TIMEOUT,
            requests_session=_push_session(),
        )
        return 'sent'
    except WebPushException as e:
        response = getattr(e, 'response', None)
        # Именно «is not None»: requests.Response при 4xx/5xx ложен в булевом контексте
        status_code = response.status_code if response is not None else None
        # 404/410 — подписки больше нет (RFC 8030): удаляем, повторять бессмысленно
        if status_code in (404, 410):
            UserPushSubscription.objects.filter(user=user).delete()
            logger.info("Removed expired push subscription for user %s", user.username)
            return 'gone'
        logger.warning("Push error for user %s: %s", user.username, e)
        return 'error'
    except (requests.ConnectionError, requests.Timeout) as e:
        logger.warning("Push service unreachable: %s", type(e).__name__)
        return 'network'
    except requests.RequestException as e:
        # Негодный адрес и т.п. — беда этой подписки, а не всего push-сервиса
        logger.warning("Push error for user %s: %s", user.username, type(e).__name__)
        return 'error'
