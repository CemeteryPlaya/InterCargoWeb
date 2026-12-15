from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from myprofile.models import ArrivalSession
from ops.arrival import arrival_session_active


def make(status='active', activity_min=None, created_min=0):
    now = timezone.now()
    s = ArrivalSession.objects.create(
        date=now.date(), status=status,
        last_activity_at=now - timedelta(minutes=activity_min) if activity_min is not None else None)
    ArrivalSession.objects.filter(pk=s.pk).update(created_at=now - timedelta(minutes=created_min))
    return s


class ArrivalTests(TestCase):
    def test_arrival_active_recent(self):
        s = make(activity_min=10, created_min=500)
        self.assertEqual(arrival_session_active(), s.pk)

    def test_arrival_stale(self):
        make(activity_min=40, created_min=500)
        self.assertIsNone(arrival_session_active())

    def test_arrival_paused(self):
        make(status='paused', activity_min=1)
        self.assertIsNone(arrival_session_active())

    def test_arrival_empty_activity_uses_created(self):
        s = make(activity_min=None, created_min=5)
        self.assertEqual(arrival_session_active(), s.pk)
        ArrivalSession.objects.all().delete()
        make(activity_min=None, created_min=60)
        self.assertIsNone(arrival_session_active())
