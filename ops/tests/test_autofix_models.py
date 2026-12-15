import datetime
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from ops.autofix_limits import almaty_day_start
from ops.mcp import load_tools
from ops.mcp.protocol import _tools_list, handle_message
from ops.mcp.registry import TOOLS, ToolContext
from ops.models import ErrorEvent, McpToken, NotificationPause
from ops.tests.test_models import make_user
from register.models import UserProfile


def rpc(method, params=None):
    msg = {'jsonrpc': '2.0', 'id': 1, 'method': method}
    if params is not None:
        msg['params'] = params
    return msg


class AllowedToolsTests(SimpleTestCase):
    def test_tool_allowed_none_means_all(self):
        self.assertTrue(McpToken(allowed_tools=None).tool_allowed('anything'))

    def test_tool_allowed_list(self):
        token = McpToken(allowed_tools=['site_health'])
        self.assertTrue(token.tool_allowed('site_health'))
        self.assertFalse(token.tool_allowed('get_error'))

    def test_call_not_allowed_is_unknown_tool(self):
        load_tools()
        ctx = ToolContext(token=McpToken(allowed_tools=['site_health']), user=None)
        closed = handle_message(rpc('tools/call', {'name': 'get_error', 'arguments': {'bogus': 1}}), ctx)
        unknown = handle_message(rpc('tools/call', {'name': 'no_such_tool', 'arguments': {'bogus': 1}}), ctx)
        self.assertEqual(closed, unknown)
        self.assertEqual(closed['error']['code'], -32602)
        self.assertEqual(closed['error']['message'], "Неизвестный инструмент")

    def test_tools_list_hides_not_allowed(self):
        load_tools()
        ctx = ToolContext(token=McpToken(allowed_tools=['site_health']), user=None)
        names = [t['name'] for t in _tools_list(ctx)['tools']]
        self.assertEqual(names, ['site_health'])
        all_names = [t['name'] for t in _tools_list(ToolContext(token=None, user=None))['tools']]
        self.assertEqual(set(all_names), set(TOOLS))


class IssueTokenToolsTests(TestCase):
    def setUp(self):
        make_user('boss', UserProfile.ROLE_MAIN_ADMIN)

    def issue(self, tools):
        out = StringIO()
        call_command('ops_issue_token', user='boss', name='k', tools=tools, stdout=out, stderr=StringIO())
        return McpToken.objects.get(name='k')

    def test_issue_token_tools_flag(self):
        self.assertEqual(self.issue('site_health,get_error').allowed_tools, ['site_health', 'get_error'])

    def test_issue_token_without_flag_means_all(self):
        self.assertIsNone(self.issue(None).allowed_tools)

    def test_issue_token_bad_tools(self):
        for bad in ('', 'site_health,', 'site_health,nope'):
            with self.subTest(bad=bad), self.assertRaises(CommandError):
                self.issue(bad)
        self.assertFalse(McpToken.objects.exists())


class PauseTests(TestCase):
    def test_single_active_pause_constraint(self):
        now = timezone.now()
        NotificationPause.objects.create(reason='a', until=now)
        with self.assertRaises(IntegrityError), transaction.atomic():
            NotificationPause.objects.create(reason='b', until=now)
        NotificationPause.objects.update(ended_at=now)
        NotificationPause.objects.create(reason='c', until=now)

    def test_window(self):
        now = timezone.now()
        active = NotificationPause(reason='a', started_at=now, until=now)
        self.assertEqual(active.window(), (now, None))
        ended = NotificationPause(reason='a', started_at=now, until=now, ended_at=now)
        self.assertEqual(ended.window(), (now, now + datetime.timedelta(minutes=1)))


class IgnoreTests(SimpleTestCase):
    def test_is_ignored_expiry(self):
        now = timezone.now()
        hour = datetime.timedelta(hours=1)
        self.assertFalse(ErrorEvent().is_ignored)
        self.assertTrue(ErrorEvent(ignored_at=now, ignored_until=now + hour).is_ignored)
        self.assertFalse(ErrorEvent(ignored_at=now - 2 * hour, ignored_until=now - hour).is_ignored)


class AlmatyDayTests(SimpleTestCase):
    def test_day_start(self):
        # 2026-12-16 20:00 UTC = 17.12 01:00 Алматы -> полночь 17.12 = 16.12 19:00 UTC
        now = datetime.datetime(2026, 12, 16, 20, 0, tzinfo=datetime.timezone.utc)
        self.assertEqual(almaty_day_start(now),
                         datetime.datetime(2026, 12, 16, 19, 0, tzinfo=datetime.timezone.utc))
