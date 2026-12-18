from datetime import timedelta

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from ops import errors
from ops.autofix_limits import IGNORES_PER_DAY
from ops.models import ErrorEvent
from ops.tests.test_errors import base
from ops.tests.test_tools_actions import ActionBase


def _make(i=0, **kw):
    now = timezone.now()
    data = dict(fingerprint=f'fp{i}', logger='l', level='ERROR', exc_type='E', message='m',
                location='x.py:1', path='', traceback='tb', process='web', count=5,
                count_at_last_alert=5, first_seen=now - timedelta(days=5), last_seen=now,
                last_alert_at=now - timedelta(hours=10))
    data.update(kw)
    return ErrorEvent.objects.create(**data)


class IgnoreToolTests(ActionBase):
    def test_ignore_sets_fields_and_baseline(self):
        ev = _make()
        res = self.call('ignore_error', id=ev.pk, reason='шум', days=10)['result']
        self.assertFalse(res.get('isError'))
        ev.refresh_from_db()
        self.assertIsNotNone(ev.ignored_at)
        self.assertEqual(ev.ignored_until - ev.ignored_at, timedelta(days=10))
        self.assertEqual(ev.ignore_reason, 'шум')
        self.assertAlmostEqual(ev.ignore_baseline, 1.0, delta=0.05)

    def test_ignore_days_bounds(self):
        ev = _make()
        for days in (0, 91, -1, 'x', True):
            r = self.call('ignore_error', id=ev.pk, reason='r', days=days)
            self.assertTrue('error' in r or r['result']['isError'], days)
        self.assertTrue(self.call('ignore_error', id=ev.pk, reason='', days=5)['result']['isError'])
        self.assertTrue(self.call('ignore_error', id=ev.pk, reason='x' * 201)['result']['isError'])
        self.assertTrue(self.call('ignore_error', id=9999, reason='r')['result']['isError'])
        ev.refresh_from_db()
        self.assertIsNone(ev.ignored_at)
        self.assertFalse(self.call('ignore_error', id=ev.pk, reason='r', days=90)['result'].get('isError'))

    def test_ignore_default_days(self):
        ev = _make()
        self.call('ignore_error', id=ev.pk, reason='r')
        ev.refresh_from_db()
        self.assertEqual(ev.ignored_until - ev.ignored_at, timedelta(days=30))

    def test_ignore_repeat_keeps_time(self):
        ev = _make()
        self.call('ignore_error', id=ev.pk, reason='first', days=5)
        ev.refresh_from_db()
        first = ev.ignored_at
        r = self.call('ignore_error', id=ev.pk, reason='second', days=7)['result']
        self.assertFalse(r.get('isError'))
        ev.refresh_from_db()
        self.assertEqual(ev.ignored_at, first)

    def test_reignore_expired_not_lifted(self):
        """Ревью FINAL M5: истёкший, но ещё не снятый игнор ставится заново (а не молча no-op)."""
        now = timezone.now()
        ev = _make(ignored_at=now - timedelta(days=40), ignored_until=now - timedelta(days=10),
                   ignore_reason='old', ignore_window_count=7, ignore_window_start=now - timedelta(days=11))
        res = self.call('ignore_error', id=ev.pk, reason='снова шум', days=30)['result']
        self.assertFalse(res.get('isError'))
        ev.refresh_from_db()
        self.assertTrue(ev.is_ignored)
        self.assertGreater(ev.ignored_at, now - timedelta(minutes=1))
        self.assertEqual(ev.ignored_until - ev.ignored_at, timedelta(days=30))
        self.assertEqual(ev.ignore_reason, 'снова шум')
        self.assertEqual(ev.ignore_window_count, 0)
        self.assertIsNone(ev.ignore_window_start)

    def test_reignore_expired_counts_toward_cap(self):
        now = timezone.now()
        for i in range(IGNORES_PER_DAY):
            self.assertFalse(self.call('ignore_error', id=_make(i).pk, reason='r')['result'].get('isError'))
        stale = _make(98, ignored_at=now - timedelta(days=40), ignored_until=now - timedelta(days=10))
        self.assertTrue(self.call('ignore_error', id=stale.pk, reason='r')['result']['isError'])
        stale.refresh_from_db()
        self.assertFalse(stale.is_ignored)

    def test_ignore_daily_cap(self):
        for i in range(IGNORES_PER_DAY):
            self.assertFalse(self.call('ignore_error', id=_make(i).pk, reason='r')['result'].get('isError'))
        extra = _make(99)
        self.assertTrue(self.call('ignore_error', id=extra.pk, reason='r')['result']['isError'])
        extra.refresh_from_db()
        self.assertIsNone(extra.ignored_at)
        # повтор уже игнорируемой группы лимит не тратит и не отклоняется ошибкой лимита
        again = ErrorEvent.objects.filter(ignored_at__isnull=False).first()
        self.assertFalse(self.call('ignore_error', id=again.pk, reason='r')['result'].get('isError'))


class IgnoreRecordTests(TestCase):
    def _ignored(self, **kw):
        ev, _ = errors.record(base())
        now = timezone.now()
        data = dict(ignored_at=now - timedelta(hours=1), ignored_until=now + timedelta(days=5),
                    ignore_baseline=1.0, last_alert_at=now - timedelta(hours=10))
        data.update(kw)
        ErrorEvent.objects.filter(pk=ev.pk).update(**data)
        return ev

    def test_ignored_no_alert(self):
        ev = self._ignored()
        e2, alert = errors.record(base())
        self.assertFalse(alert)
        e2 = ErrorEvent.objects.get(pk=ev.pk)
        self.assertEqual(e2.count, 2)
        self.assertIsNotNone(e2.ignored_at)
        self.assertEqual(e2.ignore_window_count, 1)
        self.assertIsNotNone(e2.ignore_window_start)
        _, alert = errors.record(base())
        self.assertFalse(alert)
        self.assertEqual(ErrorEvent.objects.get(pk=ev.pk).ignore_window_count, 2)

    def test_ignore_expired_alerts_again(self):
        ev = self._ignored(ignored_until=timezone.now() - timedelta(minutes=1))
        _, alert = errors.record(base())
        self.assertTrue(alert)
        e = ErrorEvent.objects.get(pk=ev.pk)
        self.assertIsNone(e.ignored_at)
        self.assertIsNone(e.ignored_until)
        self.assertEqual(e.ignore_window_count, 0)
        self.assertEqual(e.count_at_last_alert, e.count)
        _, alert = errors.record(base())
        self.assertFalse(alert)

    def test_burst_unignores(self):
        ev = self._ignored(ignore_window_start=timezone.now() - timedelta(hours=1),
                           ignore_window_count=98)
        _, a1 = errors.record(base())
        self.assertFalse(a1)
        _, a2 = errors.record(base())
        self.assertTrue(a2)
        self.assertIsNone(ErrorEvent.objects.get(pk=ev.pk).ignored_at)

    def test_burst_threshold_uses_baseline(self):
        ev = self._ignored(ignore_baseline=50.0, ignore_window_start=timezone.now(),
                           ignore_window_count=150)
        _, alert = errors.record(base())  # порог 500
        self.assertFalse(alert)
        self.assertIsNotNone(ErrorEvent.objects.get(pk=ev.pk).ignored_at)

    def test_window_resets_after_24h(self):
        ev = self._ignored(ignore_window_start=timezone.now() - timedelta(hours=25),
                           ignore_window_count=99)
        _, alert = errors.record(base())
        self.assertFalse(alert)
        e = ErrorEvent.objects.get(pk=ev.pk)
        self.assertEqual(e.ignore_window_count, 1)
        self.assertIsNotNone(e.ignored_at)

    def test_non_ignored_query_count_unchanged(self):
        errors.record(base())
        with CaptureQueriesContext(connection) as ctx:
            errors.record(base())
        self.assertEqual(len(ctx), 4)
