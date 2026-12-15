"""Запросы на исправление: план владельцу, окно «Стоп», переходы статусов."""
import datetime
import html
import re

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from ops import alerts
from ops.autofix_limits import (
    GO_ABANDON_HOURS, PLAN_WINDOW_MIN, PLANS_PER_DAY, almaty_day_start,
)
from ops.masking import scrub_secrets
from ops.models import ErrorEvent, FixRequest

S = FixRequest.Status
VERSION_RE = re.compile(r'^\d+(\.\d+){1,3}$')
PR_URL_RE = re.compile(r'^https://github\.com/CemeteryPlaya/InterCargoWeb/pull/\d+$')
ACTIVE = (S.PENDING, S.GO)
PENDING_STUCK_MIN = 5
BLOCKING = (S.PENDING, S.GO, S.PR_ONLY)

# Допустимые исходные статусы для каждого целевого (M2)
ALLOWED_FROM = {
    S.GO: (S.PENDING,),
    S.STOPPED: (S.PENDING, S.GO),
    S.MERGED: (S.GO,),
    S.PR_ONLY: (S.GO,),
    S.CLOSED: (S.PR_ONLY,),
    S.FAILED: (S.PENDING, S.GO),
    S.SKIPPED: (S.PENDING, S.GO, S.STOPPED),
    S.ABANDONED: (S.GO,),
}


class PlanRefused(Exception):
    """План отклонён (лимит, занятость, ошибки данных, недоставка)."""


class TransitionError(Exception):
    """Переход статуса недопустим."""


def stop_url(fix):
    base = (getattr(settings, 'CANONICAL_SITE_URL', '') or 'https://cargointer.kz').rstrip('/')
    return f'{base}/ops/fix/{fix.pk}/stop/'


def _stop_markup(fix):
    return {'inline_keyboard': [[
        {'text': '⛔ ' + _("Стоп"), 'callback_data': f'opsfix:stop:{fix.pk}'},
        {'text': '⛔ ' + _("Стоп (сайт)"), 'url': stop_url(fix)},
    ]]}


def normalize(now=None):
    """Ленивая нормализация R2: pending с истёкшим сроком -> go; go старше 6 ч -> abandoned."""
    now = now or timezone.now()
    FixRequest.objects.filter(
        status=S.PENDING, deadline_at__isnull=False, deadline_at__lte=now,
    ).update(status=S.GO)
    # pending без срока — план не успел уйти владельцу (сбой/обрыв): не держим активный слот
    FixRequest.objects.filter(
        status=S.PENDING, deadline_at__isnull=True,
        created_at__lt=now - datetime.timedelta(minutes=PENDING_STUCK_MIN),
    ).update(status=S.FAILED, failure_kind='undelivered')
    FixRequest.objects.filter(
        status=S.GO, deadline_at__isnull=False,
        deadline_at__lte=now - datetime.timedelta(hours=GO_ABANDON_HOURS),
    ).update(status=S.ABANDONED)


def clip_escaped(text, limit):
    text = scrub_secrets(str(text or ''))
    n = len(text)
    while n > 0 and len(html.escape(text[:n] + ('…' if n < len(text) else ''))) > limit:
        n = n * 3 // 4
    return html.escape(text[:n] + ('…' if n < len(text) else '')) if n > 0 else ''


def plan_text(fix):
    e = html.escape
    head = ['<b>' + e(_("План исправления #%(id)s") % {'id': fix.pk}) + '</b>']
    tail = [e(_("Версия: %(v)s") % {'v': fix.version}), e(fix.pr_url)]
    if fix.risky_notifications:
        tail.append(e(_("Затрагивает уведомления")))
    if fix.informational:
        tail.append(e(_("Информационно: слияние выполняет владелец")))
    else:
        tail.append(e(_("Если не нажать «Стоп» за %(m)s мин — исправление будет слито.")
                      % {'m': PLAN_WINDOW_MIN}))
    summary = clip_escaped(fix.summary, 800)
    fixed = len('\n'.join(head + [summary] + tail)) + 2
    plan = clip_escaped(fix.plan, max(0, alerts.MAX_LEN - fixed))
    return '\n'.join(head + [summary, plan] + tail)


def status_text(fix):
    e = html.escape
    lines = ['<b>' + e(_("Исправление #%(id)s: %(s)s") % {
        'id': fix.pk, 's': str(S(fix.status).label)}) + '</b>',
        clip_escaped(fix.summary, 800)]
    if fix.pr_url:
        lines.append(e(fix.pr_url))
    if fix.stopped_by:
        lines.append(e(_("Остановил: %(w)s") % {'w': fix.stopped_by}))
    if fix.result_note:
        lines.append(clip_escaped(fix.result_note, 1000))
    return '\n'.join(lines)


def _edit_messages(fix):
    try:
        alerts.edit_owner_messages(fix.messages, status_text(fix))
    except Exception:  # правка сообщения не должна ломать переход
        pass


def create_plan(token, error_ids, summary, plan, version, risky_notifications, pr_url, wait=True):
    normalize()
    if not VERSION_RE.match(str(version or '')):
        raise PlanRefused(_("version: формат 1.7 или 1.7.2"))
    if not PR_URL_RE.match(str(pr_url or '')):
        raise PlanRefused(_("pr_url: ссылка на pull request репозитория"))
    summary = str(summary or '').strip()
    plan = str(plan or '').strip()
    if not summary or not plan:
        raise PlanRefused(_("summary и plan обязательны"))
    if len(summary) > 1000 or len(plan) > 3000:
        raise PlanRefused(_("summary до 1000 и plan до 3000 символов"))
    ids = list(dict.fromkeys(error_ids))
    errors = list(ErrorEvent.objects.filter(pk__in=ids))
    if len(errors) != len(ids):
        raise PlanRefused(_("Не все ошибки найдены"))
    now = timezone.now()
    try:
        with transaction.atomic():
            if FixRequest.objects.filter(status__in=ACTIVE).exists():
                raise PlanRefused(_("Уже есть активный план"))
            if FixRequest.objects.filter(errors__in=ids, status__in=BLOCKING).exists():
                raise PlanRefused(_("По этим ошибкам уже есть незакрытый план"))
            counted = (FixRequest.objects.filter(created_at__gte=almaty_day_start(now))
                       .exclude(status=S.FAILED, failure_kind='undelivered').count())
            if counted >= PLANS_PER_DAY:
                raise PlanRefused(_("Лимит планов на сутки исчерпан"))
            fix = FixRequest.objects.create(
                summary=summary, plan=plan, version=version, pr_url=pr_url,
                risky_notifications=bool(risky_notifications), informational=not wait,
                status=S.PENDING, created_at=now, token=token)
            fix.errors.set(errors)
    except IntegrityError as exc:  # частичное ограничение: параллельный создатель успел раньше
        raise PlanRefused(_("Уже есть активный план")) from exc
    try:
        sent = alerts.send_owner(plan_text(fix), reply_markup=_stop_markup(fix) if wait else None)
    except Exception:
        sent = []
    if not sent:
        FixRequest.objects.filter(pk=fix.pk, status=S.PENDING).update(
            status=S.FAILED, failure_kind='undelivered')
        raise PlanRefused(_("План не доставлен владельцу"))
    FixRequest.objects.filter(pk=fix.pk).update(messages=sent)
    if wait:
        FixRequest.objects.filter(pk=fix.pk, status=S.PENDING).update(
            deadline_at=timezone.now() + datetime.timedelta(minutes=PLAN_WINDOW_MIN))
    else:
        FixRequest.objects.filter(pk=fix.pk, status=S.PENDING).update(
            status=S.GO, deadline_at=fix.created_at)
    fix.refresh_from_db()
    if fix.status == S.STOPPED:  # «Стоп» успел до записи сообщений
        _edit_messages(fix)
    return fix


def transition(fix_id, to, note=''):
    """Условный переход по таблице ALLOWED_FROM. -> FixRequest; иначе TransitionError."""
    if to not in ALLOWED_FROM:
        raise TransitionError(_("Недопустимый статус"))
    qs = FixRequest.objects.filter(pk=fix_id, status__in=ALLOWED_FROM[to])
    if to in (S.MERGED, S.STOPPED):
        qs = qs.filter(informational=False)
    fields = {'status': to}
    if note:
        fields['result_note'] = scrub_secrets(str(note))[:2000]
    if not qs.update(**fields):
        current = FixRequest.objects.filter(pk=fix_id).values_list('status', flat=True).first()
        if current is None:
            raise TransitionError(_("Запрос не найден"))
        raise TransitionError(_("Переход %(a)s -> %(b)s недопустим") % {'a': current, 'b': to})
    fix = FixRequest.objects.get(pk=fix_id)
    _edit_messages(fix)
    return fix


def stop(fix_id, by):
    """Кнопка «Стоп»: pending|go -> stopped. -> (успех, статус после/текущий)."""
    updated = FixRequest.objects.filter(
        pk=fix_id, status__in=ACTIVE, informational=False,
    ).update(status=S.STOPPED, stopped_at=timezone.now(), stopped_by=str(by)[:64])
    fix = FixRequest.objects.filter(pk=fix_id).first()
    if fix is None:
        return False, 'not_found'
    if not updated:
        return False, ('informational' if fix.informational and fix.status == S.GO else fix.status)
    _edit_messages(fix)
    return True, fix.status
