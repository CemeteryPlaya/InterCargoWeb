import json
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.utils import timezone

from ops.mcp.registry import TOOLS, tool
from ops.models import McpCallLog, McpToken
from register.models import UserProfile

User = get_user_model()
URL = '/mcp/'


def make_user(username, role=''):
    user = User.objects.create_user(username=username, password='pw-test-123')
    if role:
        UserProfile.objects.update_or_create(user=user, defaults={'role': role})
    return user


class ViewTests(TestCase):
    def setUp(self):
        saved = dict(TOOLS)
        self.addCleanup(lambda: (TOOLS.clear(), TOOLS.update(saved)))
        self.calls = []

        @tool('t_read', 'read', {'type': 'object', 'properties': {'phone': {'type': 'string'}}})
        def t_read(ctx, phone=''):
            return {'ok': True}

        @tool('t_act', 'act', {'type': 'object', 'properties': {}}, action=True)
        def t_act(ctx):
            self.calls.append('act')
            return {'done': True}

        self.user = make_user('boss', UserProfile.ROLE_MAIN_ADMIN)
        self.token, self.raw = McpToken.issue(self.user, 'k')
        self.client = Client()

    def post(self, body, raw=None, **headers):
        raw = self.raw if raw is None else raw
        if raw:
            headers['HTTP_AUTHORIZATION'] = f'Bearer {raw}'
        data = body if isinstance(body, str) else json.dumps(body)
        return self.client.post(URL, data=data, content_type='application/json', **headers)

    def call_msg(self, name, arguments=None):
        return {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                'params': {'name': name, 'arguments': arguments or {}}}

    def test_get_405(self):
        self.assertEqual(self.client.get(URL).status_code, 405)

    def test_no_auth_401(self):
        r = self.post({'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}, raw='')
        self.assertEqual(r.status_code, 401)
        self.assertEqual(r['WWW-Authenticate'], 'Bearer')

    def test_bad_token_401(self):
        self.assertEqual(self.post({'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}, raw='nope').status_code, 401)

    def test_revoked_401(self):
        self.token.revoked_at = timezone.now()
        self.token.save()
        self.assertEqual(self.post({'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}).status_code, 401)

    def test_demoted_user_403(self):
        UserProfile.objects.filter(user=self.user).update(role=UserProfile.ROLE_DIRECTOR)
        self.assertEqual(self.post({'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}).status_code, 403)

    def test_action_requires_allow_actions(self):
        r = self.post(self.call_msg('t_act'))
        self.assertEqual(r.status_code, 200)
        res = r.json()['result']
        self.assertIs(res['isError'], True)
        self.assertIn('ключ только для чтения', res['content'][0]['text'])
        self.assertEqual(self.calls, [])
        self.assertFalse(McpCallLog.objects.get(tool='t_act').ok)
        self.token.allow_actions = True
        self.token.save()
        r = self.post(self.call_msg('t_act'))
        self.assertIs(r.json()['result']['isError'], False)
        self.assertEqual(self.calls, ['act'])

    def test_rate_limit(self):
        old = McpCallLog.objects.create(token=self.token, tool='x')
        McpCallLog.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(seconds=120))
        McpCallLog.objects.bulk_create([McpCallLog(token=self.token, tool='x') for _ in range(59)])
        self.assertEqual(self.post(self.call_msg('t_read')).status_code, 200)
        before = McpCallLog.objects.count()
        r = self.post(self.call_msg('t_read'))
        self.assertEqual(r.status_code, 429)
        self.assertEqual(r.json()['error']['code'], -32000)
        self.assertEqual(McpCallLog.objects.count(), before)

    def test_protocol_version_header(self):
        ping = {'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}
        self.assertEqual(self.post(ping, HTTP_MCP_PROTOCOL_VERSION='1999-01-01').status_code, 400)
        self.assertEqual(self.post(ping, HTTP_MCP_PROTOCOL_VERSION='2025-06-18').status_code, 200)
        self.assertEqual(self.post(ping).status_code, 200)

    def test_foreign_origin_403(self):
        ping = {'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}
        self.assertEqual(self.post(ping, HTTP_ORIGIN='https://evil.example').status_code, 403)
        self.assertEqual(self.post(ping, HTTP_ORIGIN='http://testserver').status_code, 200)

    def test_invalid_json_parse_error(self):
        r = self.post('{')
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()['error']['code'], -32700)

    def test_batch_rejected(self):
        r = self.post([{'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}])
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()['error']['code'], -32600)

    def test_notification_202(self):
        r = self.post({'jsonrpc': '2.0', 'method': 'notifications/initialized'})
        self.assertEqual(r.status_code, 202)
        self.assertEqual(r.content, b'')

    def test_call_logged_masked(self):
        self.post(self.call_msg('t_read', {'phone': '+77066440625'}))
        log = McpCallLog.objects.get(tool='t_read')
        self.assertTrue(log.ok)
        self.assertGreaterEqual(log.duration_ms, 0)
        self.assertNotIn('77066440625', json.dumps(log.arguments))
        self.token.refresh_from_db()
        self.assertIsNotNone(self.token.last_used_at)

    def test_unfinished_call_row_marked(self):
        seen = {}

        def fake(message, ctx):
            seen['error'] = McpCallLog.objects.get(tool='t_read').error
            return {'jsonrpc': '2.0', 'id': 1, 'result': {}}
        with mock.patch('ops.views.handle_message', side_effect=fake):
            self.post(self.call_msg('t_read', {}))
        self.assertEqual(seen['error'], 'не завершён')
        self.assertNotEqual(McpCallLog.objects.get(tool='t_read').error, 'не завершён')

    def test_unknown_tool_logged_and_counted(self):
        r = self.post(self.call_msg('nope'))
        self.assertEqual(r.json()['error']['code'], -32602)
        log = McpCallLog.objects.get(tool='nope')
        self.assertFalse(log.ok)

    def test_unserializable_result_logged_not_ok(self):
        @tool('t_badkey', 'bad', {'type': 'object', 'properties': {}})
        def t_badkey(ctx):
            return {(1, 2): 'x'}

        with self.assertLogs('mcp.tools', level='ERROR'):
            r = self.post(self.call_msg('t_badkey'))
        self.assertEqual(r.status_code, 200)
        self.assertIs(r.json()['result']['isError'], True)
        self.assertFalse(McpCallLog.objects.get(tool='t_badkey').ok)

    def test_non_utf8_body(self):
        r = self.client.post(URL, data=b'\xff\xfe', content_type='application/json',
                             HTTP_AUTHORIZATION=f'Bearer {self.raw}')
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()['error']['code'], -32700)

    def test_deeply_nested_json(self):
        r = self.post('[' * 100000)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()['error']['code'], -32700)

    def test_too_big_body_413(self):
        with self.settings(DATA_UPLOAD_MAX_MEMORY_SIZE=10):
            r = self.post(self.call_msg('t_read'))
        self.assertEqual(r.status_code, 413)
        self.assertEqual(r.json()['error']['code'], -32600)

    def test_route_without_slash(self):
        r = self.client.post('/mcp', data=json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}),
                             content_type='application/json', HTTP_AUTHORIZATION=f'Bearer {self.raw}')
        self.assertEqual(r.status_code, 200)

    def test_non_call_not_logged(self):
        self.post({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
        self.assertEqual(McpCallLog.objects.count(), 0)

    def test_csrf_exempt(self):
        c = Client(enforce_csrf_checks=True)
        r = c.post(URL, data=json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}),
                   content_type='application/json', HTTP_AUTHORIZATION=f'Bearer {self.raw}')
        self.assertEqual(r.status_code, 200)

    def test_response_no_store(self):
        r = self.post({'jsonrpc': '2.0', 'id': 1, 'method': 'ping'})
        self.assertIn('no-store', r['Cache-Control'])
