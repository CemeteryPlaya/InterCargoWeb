"""Регрессии финальной волны ревью: протокол, админка, логирование, группировка, клиент, маскирование."""
import io
import json
import logging
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import Client, SimpleTestCase, TestCase, override_settings

from ops import errors, mcp_client
from ops.logging_handler import ErrorEventHandler
from ops.mcp.registry import TOOLS, ToolContext, tool
from ops.mcp.tools_read import get_error, list_errors
from ops.models import ErrorEvent, McpCallLog, McpToken
from register.models import UserProfile

User = get_user_model()


def make_boss(username='boss'):
    user = User.objects.create_user(username=username, password='pw-test-123', is_staff=True)
    UserProfile.objects.update_or_create(user=user, defaults={'role': UserProfile.ROLE_MAIN_ADMIN})
    return user


class RegistryMixin:
    def isolate_tools(self):
        saved = dict(TOOLS)
        self.addCleanup(lambda: (TOOLS.clear(), TOOLS.update(saved)))


class UnhashableToolNameTests(RegistryMixin, TestCase):
    def test_list_and_dict_names_give_invalid_params(self):
        user = make_boss()
        _token, raw = McpToken.issue(user, 'k')
        for bad in (['x'], {'a': 1}):
            msg = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': bad}}
            r = Client().post('/mcp/', data=json.dumps(msg), content_type='application/json',
                              HTTP_AUTHORIZATION=f'Bearer {raw}')
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()['error']['code'], -32602)
        self.assertEqual(McpCallLog.objects.count(), 2)
        self.assertFalse(McpCallLog.objects.filter(error='не завершён').exists())
        self.assertFalse(McpCallLog.objects.filter(ok=True).exists())


class ToolFailureLoggingTests(RegistryMixin, TestCase):
    @override_settings(OPS_ERROR_EVENTS_ENABLED=True, OPS_ERROR_EVENTS_SYNC=True)
    def test_tool_exception_reaches_error_event(self):
        self.isolate_tools()

        @tool('t_boom', 'boom', {'type': 'object', 'properties': {}})
        def t_boom(ctx):
            raise RuntimeError('kaboom')

        handler = ErrorEventHandler()
        root = logging.getLogger()
        root.addHandler(handler)
        self.addCleanup(root.removeHandler, handler)
        user = make_boss()
        _token, raw = McpToken.issue(user, 'k')
        msg = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': 't_boom'}}
        with mock.patch('ops.alerts._bot_api_send', return_value=True):
            r = Client().post('/mcp/', data=json.dumps(msg), content_type='application/json',
                              HTTP_AUTHORIZATION=f'Bearer {raw}')
        self.assertEqual(r.status_code, 200)
        ev = ErrorEvent.objects.get()
        self.assertEqual(ev.logger, 'mcp.tools')
        self.assertEqual(ev.exc_type, 'RuntimeError')


class TokenKeyAdminTests(TestCase):
    def test_key_shown_in_response_not_in_messages(self):
        boss = make_boss()
        c = Client()
        c.force_login(boss)
        r = c.post('/admin/ops/mcptoken/add/', {'name': 'laptop'})
        self.assertEqual(r.status_code, 200)
        raw_key = r.context['raw_key']
        self.assertIn(raw_key, r.content.decode())
        self.assertIn('no-store', r['Cache-Control'])
        self.assertEqual(McpToken.objects.get().prefix, raw_key[:8])
        for morsel in r.cookies.values():
            self.assertNotIn(raw_key, morsel.value)
        self.assertNotIn('messages', {k for k, v in r.cookies.items() if v.value})
        after = c.get('/admin/ops/mcptoken/')
        self.assertEqual(after.status_code, 200)
        self.assertNotIn(raw_key, after.content.decode())
        for morsel in c.cookies.values():
            self.assertNotIn(raw_key, morsel.value)


def django_q(msg, **kw):
    return dict(logger='django-q', level='ERROR', exc_type='', message=msg, location='',
                path='', traceback='', template=msg, process='qcluster', **kw)


class DjangoQFingerprintTests(SimpleTestCase):
    def test_different_funcs_split_same_func_merges(self):
        a = django_q("Failed 'myprofile.tasks.a' (cat-red-one) - boom")
        b = django_q("Failed 'myprofile.tasks.b' (cat-red-one) - boom")
        a2 = django_q("Failed 'myprofile.tasks.a' (dog-blue-two) - boom")
        self.assertNotEqual(errors.fingerprint(a), errors.fingerprint(b))
        self.assertEqual(errors.fingerprint(a), errors.fingerprint(a2))

    def test_russian_message_format(self):
        a = django_q("Ошибка «myprofile.tasks.a» (cat-red-one) — boom")
        b = django_q("Ошибка «myprofile.tasks.b» (cat-red-one) — boom")
        a2 = django_q("Ошибка «myprofile.tasks.a» (dog-blue-two) — boom")
        self.assertNotEqual(errors.fingerprint(a), errors.fingerprint(b))
        self.assertEqual(errors.fingerprint(a), errors.fingerprint(a2))
        self.assertTrue(errors._DJANGO_Q_FAILED.match(a['message']))


class RecordRepeatRefreshTests(TestCase):
    def test_repeat_refreshes_path_and_process(self):
        base = dict(logger='x.y', level='ERROR', exc_type='ValueError', message='m',
                    location='a.py:1', path='/old/', traceback='t', process='web')
        errors.record(base)
        errors.record(dict(base, path='/new/', process='bot'))
        ev = ErrorEvent.objects.get()
        self.assertEqual((ev.path, ev.process, ev.count), ('/new/', 'bot', 2))


class ClientStreamsTests(SimpleTestCase):
    def test_setup_streams_reconfigures_utf8(self):
        out, err = mock.Mock(), mock.Mock()
        with mock.patch('ops.mcp_client.sys.stdout', out), mock.patch('ops.mcp_client.sys.stderr', err):
            mcp_client._setup_streams()
        out.reconfigure.assert_called_once_with(encoding='utf-8', errors='replace')
        err.reconfigure.assert_called_once_with(encoding='utf-8', errors='replace')

    def test_streams_without_reconfigure_tolerated(self):
        with mock.patch('ops.mcp_client.sys.stdout', io.StringIO()), \
                mock.patch('ops.mcp_client.sys.stderr', io.StringIO()):
            mcp_client._setup_streams()


class ReadToolsScrubTests(TestCase):
    def test_raw_phone_masked_on_output(self):
        ErrorEvent.objects.create(
            fingerprint='f' * 40, logger='l', level='ERROR', message='client +77011234567 failed',
            path='/x/?phone=+77011234567', traceback='tel +77011234567')
        ctx = ToolContext(token=None, user=None, request=None)
        item = list_errors(ctx)['errors'][0]
        full = get_error(ctx, ErrorEvent.objects.get().pk)
        for data in (item, full):
            self.assertNotIn('77011234567', json.dumps(data, ensure_ascii=False))
