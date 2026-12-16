"""Страницы владельца: «Стоп» для запроса на исправление и решение по удержанной паузе."""
from django.shortcuts import get_object_or_404, render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods

from ops import fixes, notifications_pause
from ops.access import require_mcp_user
from ops.models import FixRequest, NotificationPause

def _by(request):
    return f'web:{request.user.get_username()}'


@require_mcp_user
@require_http_methods(['GET', 'POST'])
def fix_stop(request, fix_id):
    fix = get_object_or_404(FixRequest, pk=fix_id)
    result = None
    if request.method == 'POST':
        ok, state = fixes.stop(fix_id, by=_by(request))
        fix.refresh_from_db()
        if ok:
            result = _("Запрос остановлен.")
        else:
            result = _("Остановить не удалось. Текущий статус: %(s)s") % {
                's': fix.get_status_display()}
    return render(request, 'ops/fix_stop.html', {'fix': fix, 'result': result})


@require_mcp_user
@require_http_methods(['GET', 'POST'])
def pause_decide(request, pause_id):
    pause = get_object_or_404(NotificationPause, pk=pause_id)
    result = None
    if request.method == 'POST':
        ok, state = notifications_pause.decide(
            pause_id, request.POST.get('action', ''), by=_by(request))
        pause.refresh_from_db()
        if ok:
            result = _("Решение принято: %(s)s") % {'s': pause.get_outcome_display()}
        else:
            result = _("Решение не применено. Текущий исход: %(s)s") % {
                's': pause.get_outcome_display() or state}
    return render(request, 'ops/pause_decide.html', {
        'pause': pause, 'result': result,
        'can_decide': pause.outcome == NotificationPause.Outcome.HELD,
    })
