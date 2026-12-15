import datetime
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import IntegrityError
from django.test import TestCase
from django.utils import timezone

from ops import fixes
from ops.autofix_limits import almaty_day_start
from ops.mcp.protocol import handle_message
from ops.mcp.registry import TOOLS, ToolContext
from ops.models import ErrorEvent, FixRequest, McpCallLog, McpToken

S = FixRequest.Status
PR = 'https://github.com/CemeteryPlaya/InterCargoWeb/pull/5'
User = get_user_model()


class Base(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('boss', password='pw-test-123')
        self.token, _ = McpToken.issue(self.user, 'k', allow_actions=True)
        self.ctx = ToolContext(token=self.token, user=self.user)
        p = mock.patch('ops.alerts.send_owner', return_value=[[1, 10]])
        self.send = p.start()
        self.addCleanup(p.stop)
        p = mock.patch('ops.alerts.edit_owner_messages', return_value=1)
        self.edit = p.start()
        self.addCleanup(p.stop)
        self.e1 = self.err('a')
        self.e2 = self.err('b')

    def err(self, fp):
        return ErrorEvent.objects.create(fingerprint=fp, logger='l', level='ERROR')

    def call(self, name, **args):
        res = handle_message({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                              'params': {'name': name, 'arguments': args}}, self.ctx)['result']
        return res

    def plan(self, errs=None, **kw):
        args = dict(token=self.token, error_ids=[e.pk for e in (errs or [self.e1])],
                    summary='s', plan='p', version='1.7.1', risky_notifications=False, pr_url=PR)
        args.update(kw)
        return fixes.create_plan(**args)

    def make(self, status, **kw):
        f = FixRequest.objects.create(summary='s', plan='p', version='1.0', status=status, **kw)
        return f


class PlanTests(Base):
    def test_plan_requires_delivery(self):
        self.send.return_value = []
        with self.assertRaises(fixes.PlanRefused):
            self.plan()
        f = FixRequest.objects.get()
        self.assertEqual((f.status, f.failure_kind), ('failed', 'undelivered'))
        self.send.return_value = [[1, 2]]
        for i in range(3):
            self.plan([self.err(f'x{i}')])
            FixRequest.objects.filter(status='pending').update(status='closed')
        # undelivered не в лимите: 3 успешных прошли, 4-й упрётся
        with self.assertRaises(fixes.PlanRefused):
            self.plan()

    def test_plan_daily_cap_almaty(self):
        now = timezone.now()
        start = almaty_day_start(now)
        for _ in range(2):
            self.make(S.CLOSED)
        old = self.make(S.CLOSED)
        FixRequest.objects.filter(pk=old.pk).update(created_at=start - datetime.timedelta(minutes=1))
        self.plan()  # третья за сутки: 2 + новая; вчерашняя не в счёте
        FixRequest.objects.filter(status='pending').update(status='closed')
        with self.assertRaises(fixes.PlanRefused):
            self.plan([self.e2])

    def test_plan_one_active(self):
        self.plan()
        with self.assertRaises(fixes.PlanRefused):
            self.plan([self.e2])

    def test_plan_refuses_error_with_pr_only(self):
        f = self.make(S.PR_ONLY)
        f.errors.add(self.e1)
        with self.assertRaises(fixes.PlanRefused):
            self.plan()

    def test_plan_accepts_after_closed(self):
        f = self.make(S.CLOSED)
        f.errors.add(self.e1)
        self.assertEqual(self.plan().status, 'pending')

    def test_plan_pending_has_deadline_and_buttons(self):
        f = self.plan()
        self.assertEqual(f.messages, [[1, 10]])
        self.assertAlmostEqual(
            (f.deadline_at - timezone.now()).total_seconds(), 600, delta=10)
        markup = self.send.call_args.kwargs['reply_markup']
        row = markup['inline_keyboard'][0]
        self.assertEqual(row[0]['callback_data'], f'opsfix:stop:{f.pk}')
        self.assertTrue(row[1]['url'].endswith(f'/ops/fix/{f.pk}/stop/'))

    def test_plan_informational(self):
        f = self.plan(wait=False)
        self.assertEqual((f.status, f.informational), ('go', True))
        self.assertEqual(f.deadline_at, f.created_at)
        self.assertIsNone(self.send.call_args.kwargs['reply_markup'])
        self.assertEqual(fixes.stop(f.pk, 'tg:1'), (False, 'informational'))

    def test_get_fix_request_turns_go_after_deadline(self):
        f = self.plan()
        res = self.call('get_fix_request', id=f.pk)
        self.assertEqual(res['structuredContent']['status'], 'pending')
        FixRequest.objects.filter(pk=f.pk).update(
            deadline_at=timezone.now() - datetime.timedelta(seconds=1))
        res = self.call('get_fix_request', id=f.pk)
        self.assertEqual(res['structuredContent']['status'], 'go')

    def test_abandon_after_6h(self):
        f = self.make(S.GO, deadline_at=timezone.now() - datetime.timedelta(hours=6, minutes=1))
        fixes.normalize()
        f.refresh_from_db()
        self.assertEqual(f.status, 'abandoned')
        g = self.make(S.GO, deadline_at=timezone.now() - datetime.timedelta(hours=5))
        fixes.normalize()
        g.refresh_from_db()
        self.assertEqual(g.status, 'go')

    def test_informational_go_abandoned_after_6h(self):
        f = self.plan(wait=False)
        FixRequest.objects.filter(pk=f.pk).update(
            created_at=timezone.now() - datetime.timedelta(hours=7),
            deadline_at=timezone.now() - datetime.timedelta(hours=7))
        fixes.normalize()
        f.refresh_from_db()
        self.assertEqual(f.status, 'abandoned')

    def test_stuck_pending_without_deadline_fails(self):
        old = self.make(S.PENDING)
        FixRequest.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - datetime.timedelta(minutes=6))
        fixes.normalize()
        old.refresh_from_db()
        self.assertEqual((old.status, old.failure_kind), ('failed', 'undelivered'))
        fresh = self.make(S.PENDING)
        fixes.normalize()
        fresh.refresh_from_db()
        self.assertEqual(fresh.status, 'pending')

    def test_send_raises_marks_undelivered(self):
        self.send.side_effect = RuntimeError('db')
        with self.assertRaises(fixes.PlanRefused):
            self.plan()
        f = FixRequest.objects.get()
        self.assertEqual((f.status, f.failure_kind, f.deadline_at, f.messages), ('failed', 'undelivered', None, []))
        self.send.side_effect = None
        self.plan()  # слот свободен

    def test_plan_race_unique_constraint(self):
        """Другой создатель вставил active-строку между проверкой и вставкой:
        проверку обходим, вставку останавливает частичное ограничение БД."""
        self.make(S.PENDING)
        with mock.patch.object(fixes, 'ACTIVE', ('nope',)):
            with self.assertRaises(fixes.PlanRefused):
                self.plan()
        self.assertEqual(FixRequest.objects.filter(status__in=['pending', 'go']).count(), 1)
        self.send.assert_not_called()

    def test_unique_constraint_blocks_second_active(self):
        self.make(S.PENDING)
        with self.assertRaises(IntegrityError):
            self.make(S.GO)

    def test_list_errors_normalizes(self):
        f = self.make(S.PENDING, deadline_at=timezone.now() - datetime.timedelta(minutes=1))
        f.errors.add(self.e1)
        res = self.call('list_errors', status='all')['structuredContent']
        f.refresh_from_db()
        self.assertEqual(f.status, 'go')
        item = next(e for e in res['errors'] if e['id'] == self.e1.pk)
        self.assertEqual(item['fix_request']['status'], 'go')
        self.assertIn('ignored_until', item)

    def test_list_errors_status_open_excludes_ignored(self):
        now = timezone.now()
        ErrorEvent.objects.filter(pk=self.e1.pk).update(
            ignored_at=now, ignored_until=now + datetime.timedelta(days=1))
        ErrorEvent.objects.filter(pk=self.e2.pk).update(
            ignored_at=now - datetime.timedelta(days=2), ignored_until=now - datetime.timedelta(days=1))
        ids = lambda st: {e['id'] for e in self.call('list_errors', status=st)['structuredContent']['errors']}  # noqa: E731
        self.assertEqual(ids('open'), {self.e2.pk})
        self.assertEqual(ids('ignored'), {self.e1.pk})
        self.assertEqual(ids('all'), {self.e1.pk, self.e2.pk})

    def test_open_errors_24h_excludes_ignored(self):
        ErrorEvent.objects.filter(pk=self.e1.pk).update(ignored_at=timezone.now(), ignored_until=None)
        with mock.patch('ops.mcp.tools_read._health_checks', return_value=[]):
            res = self.call('site_health')['structuredContent']
        self.assertEqual(res['open_errors_24h'], 1)
        self.assertIsNone(res['notifications_paused'])

    def test_site_health_arrival_flag(self):
        from myprofile.models import ArrivalSession
        with mock.patch('ops.mcp.tools_read._health_checks', return_value=[]):
            self.assertIsNone(self.call('site_health')['structuredContent']['arrival_session_active'])
            s = ArrivalSession.objects.create(date=timezone.now().date(), status='active')
            self.assertEqual(self.call('site_health')['structuredContent']['arrival_session_active'], s.pk)


class TransitionTests(Base):
    def test_stop_race(self):
        f = self.make(S.MERGED)
        self.assertEqual(fixes.stop(f.pk, 'tg:1'), (False, 'merged'))
        self.assertEqual(fixes.stop(9999, 'x'), (False, 'not_found'))
        g = self.make(S.PENDING, messages=[[1, 2]])
        self.assertEqual(fixes.stop(g.pk, 'tg:1'), (True, 'stopped'))
        g.refresh_from_db()
        self.assertEqual(g.stopped_by, 'tg:1')
        self.assertIsNotNone(g.stopped_at)
        self.edit.assert_called_once()
        self.assertEqual(fixes.stop(g.pk, 'tg:2'), (False, 'stopped'))

    def test_transition_rules(self):
        ok = [(S.GO, S.MERGED), (S.GO, S.PR_ONLY), (S.GO, S.FAILED), (S.GO, S.SKIPPED),
              (S.PENDING, S.FAILED), (S.PENDING, S.SKIPPED), (S.PR_ONLY, S.CLOSED),
              (S.STOPPED, S.SKIPPED)]
        for a, b in ok:
            f = self.make(a)
            self.assertEqual(fixes.transition(f.pk, b).status, b, (a, b))
            FixRequest.objects.filter(pk=f.pk).update(status='closed')
        bad = [(S.PENDING, S.MERGED), (S.PENDING, S.CLOSED), (S.MERGED, S.FAILED),
               (S.GO, S.CLOSED), (S.CLOSED, S.PR_ONLY), (S.STOPPED, S.MERGED),
               (S.ABANDONED, S.MERGED)]
        for a, b in bad:
            f = self.make(a)
            with self.assertRaises(fixes.TransitionError, msg=(a, b)):
                fixes.transition(f.pk, b)
            FixRequest.objects.filter(pk=f.pk).update(status='closed')
        FixRequest.objects.update(status='closed')
        info = self.make(S.GO, informational=True)
        with self.assertRaises(fixes.TransitionError):
            fixes.transition(info.pk, S.MERGED)
        self.assertEqual(fixes.transition(info.pk, S.PR_ONLY).status, 'pr_only')

    def test_report_result_edits_plan_messages(self):
        f = self.make(S.GO, messages=[[1, 10]])
        res = self.call('report_fix_result', id=f.pk, status='merged', note='ok <b>')
        self.assertEqual(res['structuredContent']['status'], 'merged')
        self.assertEqual(self.edit.call_args.args[0], [[1, 10]])
        self.assertIn('&lt;b&gt;', self.edit.call_args.args[1])
        self.send.assert_called()
        bad = self.call('report_fix_result', id=f.pk, status='merged')
        self.assertTrue(bad['isError'])
        self.assertTrue(self.call('report_fix_result', id=f.pk, status='go')['isError'])


class TextAndValidationTests(Base):
    def test_plan_message_escaped_and_scrubbed(self):
        self.plan(summary='<script>x</script> Bearer abcdefghijklmnop1234567890',
                  plan='<b>' + 'я' * 2990)
        text = self.send.call_args.args[0]
        self.assertNotIn('<script>', text)
        self.assertIn('&lt;script&gt;', text)
        self.assertNotIn('abcdefghijklmnop1234567890', text)
        self.assertLessEqual(len(text), 3500)

    def test_pr_url_format(self):
        for bad in ('http://github.com/CemeteryPlaya/InterCargoWeb/pull/5',
                    'https://github.com/other/repo/pull/5', PR + '/files', ''):
            with self.assertRaises(fixes.PlanRefused):
                self.plan(pr_url=bad)

    def test_version_format(self):
        for bad in ('1', '1.7.', 'v1.7', '1.2.3.4.5', ''):
            with self.assertRaises(fixes.PlanRefused):
                self.plan(version=bad)
        self.plan(version='1.7.2')

    def test_error_ids_bounds(self):
        base = dict(summary='s', plan='p', version='1.7', risky_notifications=False, pr_url=PR)
        for bad in ([], [1] * 0 + list(range(1, 7)), ['a'], [True], [0], 'x'):
            self.assertTrue(self.call('notify_owner_plan', error_ids=bad, **base)['isError'], bad)
        self.assertTrue(self.call('notify_owner_plan', error_ids=[99999], **base)['isError'])
        ok = self.call('notify_owner_plan', error_ids=[self.e1.pk], **base)
        self.assertFalse(ok['isError'])

    def _report_row(self, token=None, ok=False, when=None):
        row = McpCallLog.objects.create(token=token or self.token, tool='send_report', ok=ok)
        if when:
            McpCallLog.objects.filter(pk=row.pk).update(created_at=when)

    def test_send_report_daily_cap(self):
        # как в view: строка текущего вызова уже есть (ok=False, не завершён)
        self._report_row()
        self.assertFalse(self.call('send_report', text='hi')['isError'])
        self._report_row()
        self.assertFalse(self.call('send_report', text='hi')['isError'])
        self._report_row()  # третий вызов за сутки (параллельные незавершённые тоже считаются)
        self.assertTrue(self.call('send_report', text='hi')['isError'])

    def test_send_report_cap_ignores_old_and_other_keys(self):
        other, _ = McpToken.issue(self.user, 'o', allow_actions=True)
        for _i in range(3):
            self._report_row(token=other)
            self._report_row(when=timezone.now() - datetime.timedelta(days=2))
        self._report_row()
        self.assertFalse(self.call('send_report', text='hi')['isError'])

    def test_send_report_escaped_and_scrubbed(self):
        self._report_row()
        self.call('send_report', text='<i>x</i> Bearer abcdefghijklmnop1234567890')
        sent = self.send.call_args.args[0]
        self.assertIn('&lt;i&gt;', sent)
        self.assertNotIn('abcdefghijklmnop1234567890', sent)

    def test_wait_false_passed_through_tool(self):
        res = self.call('notify_owner_plan', error_ids=[self.e1.pk], summary='s', plan='p',
                        version='1.7', risky_notifications=False, pr_url=PR, wait=False)
        self.assertEqual(res['structuredContent']['status'], 'go')
        self.assertTrue(res['structuredContent']['informational'])

    def test_action_flags_by_registry(self):
        from ops.mcp import load_tools
        from ops.mcp.protocol import READ_ONLY_TEXT
        load_tools()
        ro = User.objects.create_user('ro', password='pw-test-123')
        McpToken.issue(ro, 'ro', allow_actions=False)
        ctx = ToolContext(token=McpToken.objects.get(user=ro), user=ro)
        dummies = {'string': 'x', 'integer': 1, 'boolean': False, 'array': [1]}
        checked = 0
        for name, spec in TOOLS.items():
            if not spec.action:
                continue
            props = spec.input_schema.get('properties', {})
            args = {k: dummies[props[k]['type']] for k in spec.input_schema.get('required', [])}
            resp = handle_message({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                                   'params': {'name': name, 'arguments': args}}, ctx)
            self.assertIn('result', resp, name)
            self.assertTrue(resp['result']['isError'], name)
            self.assertEqual(resp['result']['content'][0]['text'], READ_ONLY_TEXT, name)
            checked += 1
        self.assertGreaterEqual(checked, 6)
        for name in ('get_fix_request', 'list_errors', 'site_health'):
            self.assertFalse(TOOLS[name].action)
        for name in ('notify_owner_plan', 'report_fix_result', 'send_report'):
            self.assertTrue(TOOLS[name].action)
