"""Сессия прихода: признак активной работы (для защиты от выката/слияния)."""
import datetime

from django.db.models.functions import Coalesce
from django.utils import timezone

from ops.autofix_limits import ARRIVAL_ACTIVE_MIN


def arrival_session_active(now=None):
    """id активной сессии прихода (status='active', последняя активность не старше
    ARRIVAL_ACTIVE_MIN мин; без last_activity_at — created_at) или None."""
    from myprofile.models import ArrivalSession
    now = now or timezone.now()
    border = now - datetime.timedelta(minutes=ARRIVAL_ACTIVE_MIN)
    row = (ArrivalSession.objects.filter(status='active')
           .annotate(activity=Coalesce('last_activity_at', 'created_at'))
           .filter(activity__gte=border).order_by('-activity')
           .values_list('pk', flat=True).first())
    return row
