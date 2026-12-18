import json
from types import SimpleNamespace

from django.conf import settings
from django.test import SimpleTestCase

from ops.mcp.protocol import SUPPORTED_VERSIONS, handle_message
from ops.mcp.registry import TOOLS, ToolContext, ToolError, tool

CTX = ToolContext(token=None, user=None)


def rpc(method, params=None, msg_id=1):
    msg = {'jsonrpc': '2.0', 'id': msg_id, 'method': method}
    if params is not None:
        msg['params'] = params
    return msg


class ProtocolTests(SimpleTestCase):
    def setUp(self):
        saved = dict(TOOLS)
        self.addCleanup(lambda: (TOOLS.clear(), TOOLS.update(saved)))

        @tool('t_read', 'read', {'type': 'object', 'properties': {'n': {'type': 'integer'}}, 'required': ['n']})
        def t_read(ctx, n):
            return {'n': n, 'текст': 'да'}

        @tool('t_act', 'act', {'type': 'object', 'properties': {}}, action=True)
        def t_act(ctx):
            return {}

        @tool('t_err', 'err', {'type': 'object', 'properties': {}})
        def t_err(ctx):
            raise ToolError('нет такого чека')

        @tool('t_badkey', 'bad', {'type': 'object', 'properties': {}})
        def t_badkey(ctx):
            return {(1, 2): 'x'}

        @tool('t_list', 'list', {'type': 'object', 'properties': {}})
        def t_list(ctx):
            return [1, 2]

        @tool('t_empty', 'empty', {'type': 'object', 'properties': {}})
        def t_empty(ctx):
            raise ToolError('')

        @tool('t_boom', 'boom', {'type': 'object', 'properties': {}})
        def t_boom(ctx):
            raise RuntimeError('secret-detail')

    def call(self, name, arguments=None):
        params = {'name': name}
        if arguments is not None:
            params['arguments'] = arguments
        return handle_message(rpc('tools/call', params), CTX)

    def test_initialize(self):
        r = handle_message(rpc('initialize', {'protocolVersion': '2025-06-18'}), CTX)['result']
        self.assertEqual(r['protocolVersion'], '2025-06-18')
        self.assertEqual(r['serverInfo'], {'name': 'intercargo', 'version': settings.APP_VERSION})
        self.assertEqual(r['capabilities'], {'tools': {}})
        self.assertTrue(r['instructions'])
        self.assertIn('ночная задача', r['instructions'])  # исключение M9: подтверждение — окно «Стоп»

    def test_initialize_unknown_version(self):
        r = handle_message(rpc('initialize', {'protocolVersion': '1999-01-01', 'extra': 1}), CTX)
        self.assertNotIn('error', r)
        self.assertEqual(r['result']['protocolVersion'], SUPPORTED_VERSIONS[0])

    def test_notification_returns_none(self):
        self.assertIsNone(handle_message({'jsonrpc': '2.0', 'method': 'notifications/initialized'}, CTX))

    def test_ping(self):
        self.assertEqual(handle_message(rpc('ping'), CTX)['result'], {})

    def test_tools_list(self):
        tools = {t['name']: t for t in handle_message(rpc('tools/list'), CTX)['result']['tools']}
        self.assertIs(tools['t_read']['annotations']['readOnlyHint'], True)
        self.assertIs(tools['t_act']['annotations']['readOnlyHint'], False)
        self.assertIn('inputSchema', tools['t_read'])

    def test_tools_call_ok(self):
        r = self.call('t_read', {'n': 3})['result']
        self.assertEqual(r['content'][0]['type'], 'text')
        self.assertEqual(json.loads(r['content'][0]['text']), r['structuredContent'])
        self.assertIs(r['isError'], False)

    def test_tools_call_tool_error(self):
        r = self.call('t_err')['result']
        self.assertIs(r['isError'], True)
        self.assertIn('нет такого чека', r['content'][0]['text'])

    def test_tools_call_unexpected_exception(self):
        with self.assertLogs('mcp.tools', level='ERROR'):
            r = self.call('t_boom')['result']
        self.assertIs(r['isError'], True)
        self.assertIn('Внутренняя ошибка инструмента', r['content'][0]['text'])
        self.assertNotIn('secret-detail', r['content'][0]['text'])
        self.assertNotIn('Traceback', r['content'][0]['text'])

    def test_unserializable_result_is_tool_error(self):
        with self.assertLogs('mcp.tools', level='ERROR'):
            r = self.call('t_badkey')['result']
        self.assertIs(r['isError'], True)
        self.assertIn('Внутренняя ошибка инструмента', r['content'][0]['text'])

    def test_non_dict_result_wrapped(self):
        r = self.call('t_list')['result']
        self.assertEqual(r['structuredContent'], {'result': [1, 2]})

    def test_empty_tool_error_fallback(self):
        r = self.call('t_empty')['result']
        self.assertIs(r['isError'], True)
        self.assertIn('Внутренняя ошибка инструмента', r['content'][0]['text'])

    def test_action_refused_for_readonly_token(self):
        ctx = ToolContext(token=SimpleNamespace(allow_actions=False), user=None)
        r = handle_message(rpc('tools/call', {'name': 't_act', 'arguments': {}}), ctx)['result']
        self.assertIs(r['isError'], True)
        self.assertIn('ключ только для чтения', r['content'][0]['text'])

    def test_action_allowed_for_actions_token(self):
        ctx = ToolContext(token=SimpleNamespace(allow_actions=True), user=None)
        r = handle_message(rpc('tools/call', {'name': 't_act', 'arguments': {}}), ctx)['result']
        self.assertIs(r.get('isError', False), False)

    def test_action_fails_closed_without_token_or_flag(self):
        for token in (None, SimpleNamespace()):
            with self.subTest(token=token):
                ctx = ToolContext(token=token, user=None)
                r = handle_message(rpc('tools/call', {'name': 't_act', 'arguments': {}}), ctx)['result']
                self.assertIs(r['isError'], True)
                self.assertIn('ключ только для чтения', r['content'][0]['text'])

    def test_unknown_method(self):
        self.assertEqual(handle_message(rpc('nope'), CTX)['error']['code'], -32601)

    def test_unknown_tool(self):
        self.assertEqual(self.call('nope')['error']['code'], -32602)

    def test_invalid_arguments(self):
        self.assertEqual(self.call('t_read', [1])['error']['code'], -32602)
        self.assertEqual(self.call('t_read', {})['error']['code'], -32602)
        self.assertEqual(self.call('t_read', {'n': 'x'})['error']['code'], -32602)
        self.assertEqual(self.call('t_read', {'n': True})['error']['code'], -32602)
        self.assertEqual(self.call('t_read', {'n': 1, 'z': 2})['error']['code'], -32602)

    def test_not_jsonrpc(self):
        self.assertEqual(handle_message({'id': 1, 'method': 'ping'}, CTX)['error']['code'], -32600)
        self.assertEqual(handle_message([], CTX)['error']['code'], -32600)
