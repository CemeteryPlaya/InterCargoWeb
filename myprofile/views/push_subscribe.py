import ipaddress
import json
import logging
from urllib.parse import urlsplit

import requests
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.conf import settings
from django.views.decorators.http import require_POST
from pywebpush import webpush, WebPushException

from myprofile.models import UserPushSubscription

logger = logging.getLogger(__name__)

PUSH_TIMEOUT = 10  # секунды: зависший push-сервис не должен держать всю очередь


def push_host(data):
    """Хост push-сервиса из данных подписки или None, если подписка непригодна.

    Подписку присылает браузер клиента, поэтому данным не доверяем: нужны https на
    обычное доменное имя (не IP, не localhost, без порта и логина) и оба ключа."""
    if not isinstance(data, dict):
        return None
    endpoint, keys = data.get('endpoint'), data.get('keys')
    if not isinstance(endpoint, str) or not isinstance(keys, dict):
        return None
    if not all(isinstance(keys.get(k), str) and keys[k] for k in ('p256dh', 'auth')):
        return None
    try:
        url = urlsplit(endpoint)
        host, port = url.hostname or '', url.port
    except ValueError:
        return None
    if url.scheme != 'https' or port not in (None, 443) or '@' in url.netloc or '.' not in host:
        return None
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return host
    return None


@login_required
@require_POST
def save_push_subscription(request):
    """Сохраняет push-подписку браузера для текущего пользователя."""
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)

    if push_host(data) is None:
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
