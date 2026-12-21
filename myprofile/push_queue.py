"""Outbox-очередь browser push-уведомлений.

Уведомления создаются в БД с push_status='pending' (notify_in_user_language)
и отправляются фоновым воркером бота (tgbot/bot/workers/push.py) —
HTTP-запросы к push-сервисам никогда не выполняются в веб-запросе.
"""
import logging
from datetime import timedelta
from urllib.parse import urlsplit

from django.db.models import F
from django.utils import timezone

logger = logging.getLogger(__name__)

MAX_PUSH_ATTEMPTS = 3
BATCH_LIMIT = 200
# Пока push-сервис недоступен, свежие уведомления ждут, не расходуя попытки
NETWORK_GRACE = timedelta(hours=1)


def send_pending_push(limit=BATCH_LIMIT):
    """Отправляет накопившиеся push. Возвращает число успешно отправленных."""
    from myprofile.models import Notification, UserPushSubscription
    from myprofile.views.push_subscribe import send_push
    from ops.notifications_pause import queue_filter

    qs = Notification.objects.filter(
        push_status=Notification.PUSH_PENDING, push_attempts__lt=MAX_PUSH_ATTEMPTS)
    # Пауза уведомлений: исключения — в SQL до среза (спека 5.4)
    pause_q = queue_filter('push')
    if pause_q is not None:
        qs = qs.filter(pause_q)
    pending = list(qs.select_related('user').order_by('created_at')[:limit])
    if not pending:
        _fail_exhausted()
        return 0

    # Пользователи без подписки — skipped одним запросом
    user_ids = {n.user_id for n in pending}
    hosts = {
        user_id: urlsplit(str((data or {}).get('endpoint', ''))).netloc
        for user_id, data in UserPushSubscription.objects.filter(user_id__in=user_ids)
        .values_list('user_id', 'subscription_data')
    }
    no_sub_ids = [n.id for n in pending if n.user_id not in hosts]
    if no_sub_ids:
        Notification.objects.filter(id__in=no_sub_ids).update(
            push_status=Notification.PUSH_SKIPPED)

    sent = 0
    down_hosts = set()  # недоступные в этом проходе push-сервисы: остальные не задерживаем
    grace_start = timezone.now() - NETWORK_GRACE
    for n in pending:
        if n.user_id not in hosts or hosts[n.user_id] in down_hosts:
            continue
        result = send_push(n.user, "Inter Cargo", n.message, "/profile/notifications/")
        if result == 'sent':
            Notification.objects.filter(id=n.id).update(push_status=Notification.PUSH_SENT)
            sent += 1
        elif result == 'error':
            # временная ошибка — повторим в следующий проход
            Notification.objects.filter(id=n.id).update(push_attempts=F('push_attempts') + 1)
        elif result == 'network':
            down_hosts.add(hosts[n.user_id])
            if n.created_at < grace_start:
                Notification.objects.filter(id=n.id).update(push_attempts=F('push_attempts') + 1)
        else:  # 'skipped' | 'no_sub' | 'gone'
            Notification.objects.filter(id=n.id).update(push_status=Notification.PUSH_SKIPPED)

    _fail_exhausted()
    return sent


def _fail_exhausted():
    """Исчерпавшие попытки — помечаем failed, чтобы не блокировали очередь."""
    from myprofile.models import Notification
    Notification.objects.filter(
        push_status=Notification.PUSH_PENDING,
        push_attempts__gte=MAX_PUSH_ATTEMPTS,
    ).update(push_status=Notification.PUSH_FAILED)
