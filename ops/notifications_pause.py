"""Пауза уведомлений (спека R1, 5.4).

Активная пауза (`ended_at IS NULL`, `now < until`) — воркеры шлют только тревоги (`alert`).
Истёкшая, но не снятая — держит своё окно, открытое справа, пока `tick` не вызовет `end_pause`.
Снятие: ≤ HOLD_THRESHOLD_RECIPIENTS получателей в окне — `auto_sent`; больше — `held`,
окно `[started_at, ended_at + 1 мин)` удерживается до решения владельца или срока.
Все исключения — в SQL до среза выборки воркера (`queue_filter`).
"""
import datetime
import html
import logging
import re

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext as _

from ops import alerts
from ops.autofix_limits import (
    HELD_EXPIRY_ACTION, HOLD_DECISION_HOURS, HOLD_THRESHOLD_RECIPIENTS, PAUSE_MAX_MIN,
    PAUSE_MIN_MIN, PAUSE_TOTAL_MIN_PER_DAY, PAUSES_PER_DAY, almaty_day_start,
)
from ops.masking import scrub_secrets
from ops.models import NotificationPause

logger = logging.getLogger(__name__)

O = NotificationPause.Outcome
MAX_REASON = 200
SHA_RE = re.compile(r'^[0-9a-f]{7,40}$')
ALERT = 'alert'
ACTIONS = {'send': O.OWNER_SENT, 'drop': O.OWNER_DROPPED}


class PauseRefused(Exception):
    """Пауза не поставлена/не продлена (пределы, данные, гонка)."""


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def pause_url(pause_id):
    base = (getattr(settings, 'CANONICAL_SITE_URL', '') or 'https://cargointer.kz').rstrip('/')
    return f'{base}/ops/pause/{pause_id}/'


# --- выборка воркеров ------------------------------------------------------------------------

def queue_filter(kind):
    """Q для `.filter()` выборки воркера (`kind` — 'tg' или 'push'); None — паузы нет или сбой."""
    try:
        now = timezone.now()
        pauses = list(NotificationPause.objects.filter(
            Q(ended_at__isnull=True) | Q(outcome=O.HELD)))
        if not pauses:
            return None
        alert = Q(notification_type=ALERT) if kind == 'tg' else None
        if any(p.ended_at is None and p.until > now for p in pauses):
            return alert if alert is not None else Q(pk__in=[])
        q = Q()
        for p in pauses:
            start, end = p.window()
            if end is None:  # срок вышел, тик ещё не снял — окно открыто справа
                q &= ~Q(created_at__gte=start)
            else:
                q &= ~Q(created_at__gte=start, created_at__lt=end)
        return q | alert if alert is not None else q
    except Exception as exc:
        logger.warning('notification pause filter failed: %s', type(exc).__name__)
        return None


def reminders_paused():
    """Только активная пауза (`ended_at IS NULL AND until > now`); сбой — паузы нет."""
    try:
        return NotificationPause.objects.filter(
            ended_at__isnull=True, until__gt=timezone.now()).exists()
    except Exception as exc:
        logger.warning('notification pause check failed: %s', type(exc).__name__)
        return False


def status():
    """Для site_health: None или {until, reason, outcome} (активная, иначе последняя held)."""
    p = (NotificationPause.objects.filter(ended_at__isnull=True).first()
         or NotificationPause.objects.filter(outcome=O.HELD).order_by('-started_at').first())
    if p is None:
        return None
    return {'until': p.until.isoformat(), 'reason': p.reason, 'outcome': p.outcome}


# --- строки окна ------------------------------------------------------------------------------

def _window_rows(start, end):
    """Ожидающие строки окна: (Telegram без alert, push)."""
    from myprofile.models import Notification
    from tgbot.models import TelegramNotification
    tg = (TelegramNotification.objects.filter(is_sent=False, created_at__gte=start)
          .exclude(notification_type=ALERT))
    push = Notification.objects.filter(push_status=Notification.PUSH_PENDING, created_at__gte=start)
    if end is not None:
        tg = tg.filter(created_at__lt=end)
        push = push.filter(created_at__lt=end)
    return tg, push


def count_recipients(start, end):
    """R1: различные user_id по Telegram (без alert) и push (только с подпиской)."""
    from myprofile.models import UserPushSubscription
    tg, push = _window_rows(start, end)
    users = set(tg.values_list('user_id', flat=True).distinct())
    users |= set(push.filter(user_id__in=UserPushSubscription.objects.values('user_id'))
                 .values_list('user_id', flat=True).distinct())
    return len(users)


def _drop_window(pause, now, why='отменено владельцем'):
    tg, push = _window_rows(*pause.window())
    from myprofile.models import Notification
    tg.update(is_sent=True, sent_at=now,
              last_error=f'PERMANENT: {why} (пауза {pause.pk})')
    push.update(push_status=Notification.PUSH_SKIPPED)


# --- постановка -------------------------------------------------------------------------------

def _used_minutes(day_start, now, exclude_pk=None):
    total = datetime.timedelta()
    for p in NotificationPause.objects.filter(started_at__gte=day_start).exclude(pk=exclude_pk):
        end = min(p.until, p.ended_at) if p.ended_at else p.until
        total += max(datetime.timedelta(), end - p.started_at)
    return total


def start_or_extend(token, minutes, reason, sha='', now=None):
    """Ставит паузу или продлевает активную (в пределах PAUSE_MAX_MIN от её начала)."""
    if not _is_int(minutes) or not PAUSE_MIN_MIN <= minutes <= PAUSE_MAX_MIN:
        raise PauseRefused(_("minutes: целое от %(a)s до %(b)s") % {'a': PAUSE_MIN_MIN, 'b': PAUSE_MAX_MIN})
    if not isinstance(reason, str) or not reason.strip() or len(reason) > MAX_REASON:
        raise PauseRefused(_("reason: непустая строка до %(n)s символов") % {'n': MAX_REASON})
    sha = sha or ''
    if not isinstance(sha, str) or (sha and not SHA_RE.match(sha)):
        raise PauseRefused(_("sha: 7–40 шестнадцатеричных символов"))
    reason = scrub_secrets(reason.strip())[:MAX_REASON]
    now = now or timezone.now()
    tick(now)
    day_start = almaty_day_start(now)
    limit = datetime.timedelta(minutes=PAUSE_TOTAL_MIN_PER_DAY)
    active = NotificationPause.objects.filter(ended_at__isnull=True).first()
    if active is not None:
        if active.until <= now:
            raise PauseRefused(_("Предыдущая пауза ещё не снята"))
        new_until = max(active.until, now + datetime.timedelta(minutes=minutes))
        if new_until > active.started_at + datetime.timedelta(minutes=PAUSE_MAX_MIN):
            raise PauseRefused(_("Продление — не больше %(n)s мин от начала паузы") % {'n': PAUSE_MAX_MIN})
        own = new_until - active.started_at if active.started_at >= day_start else datetime.timedelta()
        if _used_minutes(day_start, now, exclude_pk=active.pk) + own > limit:
            raise PauseRefused(_("Предел %(n)s мин пауз за сутки") % {'n': PAUSE_TOTAL_MIN_PER_DAY})
        fields = {'until': new_until}
        if sha:
            fields['sha'] = sha
        if not NotificationPause.objects.filter(
                pk=active.pk, ended_at__isnull=True, until__gt=now).update(**fields):
            raise PauseRefused(_("Пауза уже снята"))
        active.refresh_from_db()
        return active
    if NotificationPause.objects.filter(started_at__gte=day_start).count() >= PAUSES_PER_DAY:
        raise PauseRefused(_("Предел %(n)s пауз за сутки") % {'n': PAUSES_PER_DAY})
    if _used_minutes(day_start, now) + datetime.timedelta(minutes=minutes) > limit:
        raise PauseRefused(_("Предел %(n)s мин пауз за сутки") % {'n': PAUSE_TOTAL_MIN_PER_DAY})
    try:
        with transaction.atomic():
            return NotificationPause.objects.create(
                reason=reason, sha=sha, started_at=now,
                until=now + datetime.timedelta(minutes=minutes), token=token)
    except IntegrityError as exc:  # параллельная постановка успела раньше
        raise PauseRefused(_("Уже есть активная пауза")) from exc


# --- снятие и решения -------------------------------------------------------------------------

def _held_text(pause):
    e = html.escape
    return '\n'.join([
        '<b>' + e(_("Пауза уведомлений #%(id)s снята") % {'id': pause.pk}) + '</b>',
        e(_("Причина: %(r)s") % {'r': pause.reason}),
        e(_("В очереди уведомления для %(n)s получателей (порог %(t)s).") % {
            'n': pause.held_recipients, 't': HOLD_THRESHOLD_RECIPIENTS}),
        e(_("Отправить или удалить? Без решения за %(h)s ч — удалятся автоматически.")
          % {'h': HOLD_DECISION_HOURS}),
    ])


def _held_markup(pause):
    return {'inline_keyboard': [
        [{'text': '✅ ' + _("Отправить"), 'callback_data': f'opsnotif:send:{pause.pk}'},
         {'text': '🗑 ' + _("Удалить"), 'callback_data': f'opsnotif:drop:{pause.pk}'}],
        [{'text': _("Решить на сайте"), 'url': pause_url(pause.pk)}],
    ]}


def decision_text(pause, by=''):
    e = html.escape
    lines = [
        '<b>' + e(_("Пауза уведомлений #%(id)s: %(o)s") % {
            'id': pause.pk, 'o': str(O(pause.outcome).label)}) + '</b>',
        e(_("Причина: %(r)s") % {'r': pause.reason}),
        e(_("Получателей: %(n)s") % {'n': pause.held_recipients}),
    ]
    if by:
        lines.append(e(_("Решил: %(w)s") % {'w': by}))
    return '\n'.join(lines)


def end_pause(pause, reason):
    """Снятие: условно ставит ended_at и исход R1. Повтор безопасен. -> NotificationPause."""
    now = timezone.now()
    n = count_recipients(pause.started_at, None)
    if n <= HOLD_THRESHOLD_RECIPIENTS:
        fields = {'outcome': O.AUTO_SENT}
    else:
        fields = {'outcome': O.HELD,
                  'decision_deadline': now + datetime.timedelta(hours=HOLD_DECISION_HOURS)}
    updated = NotificationPause.objects.filter(pk=pause.pk, ended_at__isnull=True).update(
        ended_at=now, held_recipients=n, **fields)
    pause.refresh_from_db()
    if not updated:
        return pause
    logger.info('notification pause #%s ended (%s): %s, %s recipients',
                pause.pk, reason, pause.outcome, n)
    if pause.outcome == O.HELD:
        try:
            sent = alerts.send_owner(_held_text(pause), reply_markup=_held_markup(pause))
        except Exception as exc:
            logger.warning('notification pause owner message failed: %s', type(exc).__name__)
            sent = []
        if sent:
            NotificationPause.objects.filter(pk=pause.pk).update(messages=sent)
            pause.refresh_from_db()
        else:
            # Владелец не узнал о паузе — по сроку окно будет отправлено, не удалено (_expire).
            logger.error('notification pause #%s held, owner message not delivered (%s recipients)',
                         pause.pk, n)
    return pause


def _apply(pause_id, outcome, drop, why='отменено владельцем'):
    """Условный переход held -> outcome (с пометкой окна при drop) одной транзакцией."""
    now = timezone.now()
    with transaction.atomic():
        pause = (NotificationPause.objects.select_for_update()
                 .filter(pk=pause_id, outcome=O.HELD).first())
        if pause is None:
            return None
        n = count_recipients(*pause.window())
        if drop:
            _drop_window(pause, now, why)
        if not NotificationPause.objects.filter(pk=pause_id, outcome=O.HELD).update(
                outcome=outcome, held_recipients=n):
            raise IntegrityError('pause decision race')  # откат пометок окна
    pause.refresh_from_db()
    return pause


def _edit(pause, by=''):
    try:
        alerts.edit_owner_messages(pause.messages, decision_text(pause, by))
    except Exception as exc:
        logger.warning('notification pause message edit failed: %s', type(exc).__name__)


def decide(pause_id, action, by):
    """Решение владельца по held-паузе. -> (успех, исход после / текущий / код ошибки)."""
    if action not in ACTIONS:
        return False, 'bad_action'
    try:
        pause = _apply(pause_id, ACTIONS[action], drop=action == 'drop')
    except IntegrityError:
        pause = None
    if pause is None:
        current = NotificationPause.objects.filter(pk=pause_id).values_list('outcome', flat=True).first()
        return False, ('not_found' if current is None else current)
    _edit(pause, str(by)[:64])
    return True, pause.outcome


def _expire(pause_id):
    # Вопрос владельцу не был доставлен (messages пуст) — удалять молча нельзя: отправляем.
    notified = NotificationPause.objects.filter(pk=pause_id).values_list('messages', flat=True).first()
    drop = HELD_EXPIRY_ACTION == 'drop' and bool(notified)
    try:
        pause = _apply(pause_id, O.EXPIRED_DROPPED if drop else O.AUTO_SENT, drop=drop,
                       why='отменено по сроку решения')
    except IntegrityError:
        return
    if pause is None:
        return
    _edit(pause)
    try:
        alerts.send_owner(html.escape(
            (_("Удержанные уведомления паузы #%(id)s удалены: решения не было %(h)s ч.") if drop
             else _("Удержанные уведомления паузы #%(id)s отправлены: решения не было %(h)s ч."))
            % {'id': pause.pk, 'h': HOLD_DECISION_HOURS}))
    except Exception as exc:
        logger.warning('notification pause owner message failed: %s', type(exc).__name__)


def tick(now=None):
    """Проход воркера: снять истёкшие паузы, применить срок решения held. Сбой по одной
    паузе не мешает остальным (окно истёкшей паузы держит queue_filter)."""
    now = now or timezone.now()
    for pause in NotificationPause.objects.filter(ended_at__isnull=True, until__lte=now):
        try:
            end_pause(pause, 'expired')
        except Exception as exc:
            logger.warning('notification pause #%s auto-end failed: %s', pause.pk, type(exc).__name__)
    for pk in NotificationPause.objects.filter(
            outcome=O.HELD, decision_deadline__lte=now).values_list('pk', flat=True):
        try:
            _expire(pk)
        except Exception as exc:
            logger.warning('notification pause #%s expiry failed: %s', pk, type(exc).__name__)
