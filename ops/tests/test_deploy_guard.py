"""Команда deploy_guard: защита сессии прихода при выкате (спека 5.7)."""
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.db import DatabaseError
from django.test import TestCase
from django.utils import timezone

from myprofile.models import ArrivalSession


def run_guard():
    """(код выхода, stdout, stderr) команды deploy_guard."""
    out, err = StringIO(), StringIO()
    code = 0
    try:
        call_command('deploy_guard', stdout=out, stderr=err)
    except SystemExit as exc:
        code = exc.code
    return code, out.getvalue(), err.getvalue()


class DeployGuardTests(TestCase):
    def test_free_without_sessions(self):
        self.assertEqual(run_guard(), (0, '', ''))

    def test_free_with_stale_or_paused_sessions(self):
        now = timezone.now()
        ArrivalSession.objects.create(date=now.date(), status='active',
                                      last_activity_at=now - timedelta(minutes=45))
        ArrivalSession.objects.create(date=now.date(), status='paused', last_activity_at=now)
        code, out, _ = run_guard()
        self.assertEqual((code, out), (0, ''))

    def test_busy_prints_one_line_and_exits_3(self):
        now = timezone.now()
        s = ArrivalSession.objects.create(date=now.date(), status='active',
                                          last_activity_at=now - timedelta(minutes=2))
        code, out, err = run_guard()
        self.assertEqual(code, 3)
        self.assertEqual(out, f'arrival_session_active id={s.pk}\n')
        self.assertEqual(err, '')

    def test_db_failure_exits_4_with_one_line(self):
        with mock.patch('ops.management.commands.deploy_guard.arrival_session_active',
                        side_effect=DatabaseError('connection refused password=secret')):
            code, out, err = run_guard()
        self.assertEqual(code, 4)
        self.assertEqual(out, 'guard_error DatabaseError\n')
        self.assertEqual(len(err.splitlines()), 1)
        self.assertIn('DatabaseError', err)
        self.assertNotIn('secret', out + err)

    def test_any_exception_exits_4(self):
        with mock.patch('ops.management.commands.deploy_guard.arrival_session_active',
                        side_effect=RuntimeError('boom')):
            code, out, _ = run_guard()
        self.assertEqual((code, out), (4, 'guard_error RuntimeError\n'))
