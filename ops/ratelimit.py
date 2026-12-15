from datetime import timedelta

from django.utils import timezone

from ops.models import McpCallLog


LIMIT = 60


def allow(token_id, limit=LIMIT):
    since = timezone.now() - timedelta(seconds=60)
    return McpCallLog.objects.filter(token_id=token_id, created_at__gte=since).count() < limit
