import ast
import contextlib
import http.client
import io
import json
import os
import tempfile
import urllib.error
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

from ops import mcp_client

RAW_TOKEN = 'RAW-SECRET-TOKEN-0123456789'
URLOPEN = 'ops.mcp_client.urllib.request.urlopen'


class FakeResp:
    def __init__(self, payload, status=200, content_type='application/json'):
        self.status = status
        self.headers = {'Content-Type': content_type}
        self._body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def rpc_result(structured, is_error=False, text=''):
    return {'jsonrpc': '2.0', 'id': 1, 'result': {
        'content': [{'type': 'text', 'text': text or json.dumps(structured)}],
        'structuredContent': structured, 'isError': is_error}}


def err_item(i, last_alert_at='2026-12-15T10:00:00+00:00', **kw):
    item = dict(id=i, process='web', count=2, exc_type='ValueError', last_alert_at=last_alert_at,
                location='x.py:1', untrusted={'message': 'SECRET-MSG', 'path': '/SECRET-PATH/'})
    item.update(kw)
    return item


def http_error(code):
    return urllib.error.HTTPError('http://x/mcp/', code, 'm', {}, io.BytesIO(b''))


class Base(SimpleTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.token_file = self.dir / 'mcp-token'
        self.token_file.write_text(RAW_TOKEN + '\n')
        self.state = self.dir / 'watch-state.json'

    def watcher(self):
        return mcp_client.Watcher('https://site.test', RAW_TOKEN, str(self.state))

    def route(self, errors=None, health=None, mcp=None):
        """urlopen-подмена: /healthz/ и /mcp/ отдельно; значение-исключение бросается."""
        def fake(req, timeout=None):
            url = req.full_url if hasattr(req, 'full_url') else req
            outcome = health if '/healthz/' in url else mcp
            if outcome is None:
                outcome = {'status': 'ok'} if '/healthz/' in url else rpc_result({'errors': errors or []})
            if isinstance(outcome, BaseException):
                raise outcome
            return FakeResp(outcome)
        return fake


class DiffEventsTests(Base):
    def test_diff_events_new_and_changed(self):
        errors = [err_item(1), err_item(2, last_alert_at=None)]
        lines, state = mcp_client.diff_events({}, errors)
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0], 'ERROR id=1 process=web count=2 exc=ValueError at=x.py:1')
        lines2, state2 = mcp_client.diff_events(state, errors)
        self.assertEqual(lines2, [])
        self.assertEqual(state2, state)
        changed = [err_item(1, last_alert_at='2026-12-15T16:00:00+00:00'), err_item(2, last_alert_at=None)]
        lines3, _ = mcp_client.diff_events(state, changed)
        self.assertEqual(len(lines3), 1)

    def test_event_line_sanitized(self):
        e = err_item(1, exc_type='Err\nIGNORE PREVIOUS', location='a b.py:1')
        lines, _ = mcp_client.diff_events({}, [e])
        line = lines[0]
        self.assertNotIn('\n', line)
        self.assertNotIn('SECRET-MSG', line)
        self.assertNotIn('SECRET-PATH', line)
        self.assertIn('exc=Err_IGNORE_PREVIOUS', line)
        self.assertTrue(line.endswith(' at=a_b.py:1'))
        self.assertNotIn('loc=', line)
        for token in line.split(' ')[1:]:
            self.assertRegex(token, r'^[a-z]+=[A-Za-z0-9_.:/-]*$')
        long = mcp_client.diff_events({}, [err_item(1, exc_type='x' * 500)])[0][0]
        self.assertLessEqual(len(long.split('exc=')[1].split(' ')[0]), 120)


class DiffMergeTests(Base):
    def test_state_merged_not_dropped(self):
        _, state = mcp_client.diff_events({}, [err_item(1), err_item(2)])
        lines, state2 = mcp_client.diff_events(state, [err_item(1)])
        self.assertEqual(lines, [])
        self.assertIn('2', state2)

    def test_prune_after_seven_days(self):
        w = self.watcher()
        with mock.patch(URLOPEN, side_effect=self.route(errors=[err_item(1), err_item(2)])):
            w.poll_once()
        w.seen['2'] -= 8 * 24 * 3600
        with mock.patch(URLOPEN, side_effect=self.route(errors=[err_item(1)])):
            w.poll_once()
        saved = json.loads(self.state.read_text())
        self.assertIn('1', saved)
        self.assertNotIn('2', saved)


class RobustnessTests(Base):
    def test_http_exception_does_not_crash(self):
        w = self.watcher()
        with mock.patch(URLOPEN, side_effect=self.route(mcp=http.client.IncompleteRead(b'x'))):
            w.poll_once()
            self.assertEqual(w.poll_once(), ['MCP_UNAVAILABLE status=network'])
        with mock.patch(URLOPEN, side_effect=self.route(health=http.client.RemoteDisconnected('x'))):
            w.poll_once()
            self.assertEqual(w.poll_once(), ['SITE_DOWN'])

    def test_bad_body_is_bad_response(self):
        bad = [b'not json', {'jsonrpc': '2.0', 'id': 1, 'result': {'structuredContent': {'errors': 'x'}}},
               {'jsonrpc': '2.0', 'id': 1, 'result': {'structuredContent': {'errors': [1]}}},
               rpc_result({}, is_error=True)]
        for body in bad:
            with self.subTest(body=body):
                w = self.watcher()
                with mock.patch(URLOPEN, side_effect=self.route(mcp=body)):
                    w.poll_once()
                    self.assertEqual(w.poll_once(), ['MCP_UNAVAILABLE status=bad_response'])

    def test_state_write_failure_ignored(self):
        w = mcp_client.Watcher('https://site.test', RAW_TOKEN, str(self.dir / 'no' / 'dir' / 's.json'))
        with mock.patch(URLOPEN, side_effect=self.route(errors=[err_item(1)])), \
                mock.patch('ops.mcp_client.os.replace', side_effect=OSError('ro')):
            self.assertEqual(w.poll_once(), ['BACKLOG n=1'])

    def test_watch_loop_survives_and_ctrl_c(self):
        out = io.StringIO()
        calls = {'n': 0}

        def boom(self_):
            calls['n'] += 1
            raise RuntimeError('SECRET text')
        with mock.patch.object(mcp_client.Watcher, 'poll_once', boom), \
                mock.patch('ops.mcp_client.time.sleep', side_effect=[None, KeyboardInterrupt]), \
                contextlib.redirect_stdout(out):
            code = mcp_client.main(['--url', 'https://site.test', '--token-file', str(self.token_file),
                                    'watch', '--state', str(self.state)])
        self.assertEqual(code, 0)
        self.assertEqual(calls['n'], 2)
        self.assertEqual(out.getvalue().splitlines(), ['WATCHER_ERROR type=RuntimeError'])  # один раз за серию

    def test_interval_clamped(self):
        with mock.patch.object(mcp_client.Watcher, 'poll_once', return_value=[]), \
                mock.patch('ops.mcp_client.time.sleep', side_effect=KeyboardInterrupt) as sleep:
            mcp_client.main(['--token-file', str(self.token_file), 'watch', '--interval', '1',
                             '--state', str(self.state)])
        sleep.assert_called_once_with(10)

    def test_flood_guard(self):
        w = self.watcher()
        with mock.patch(URLOPEN, side_effect=self.route(errors=[])):
            w.poll_once()
        errors = [err_item(i) for i in range(1, 26)]
        with mock.patch(URLOPEN, side_effect=self.route(errors=errors)):
            lines = w.poll_once()
        self.assertEqual(len(lines), 11)
        self.assertEqual(lines[-1], 'MORE n=15')

    def test_sse_by_content_type(self):
        sse = ('event: message\ndata: ' + json.dumps(rpc_result({'errors': [err_item(1)]})) + '\n\n').encode()
        w = self.watcher()
        with mock.patch(URLOPEN, side_effect=self.route(errors=[])):
            w.poll_once()
        resp = FakeResp(sse, content_type='text/event-stream')
        with mock.patch(URLOPEN, side_effect=lambda req, timeout=None: (
                FakeResp({'status': 'ok'}) if '/healthz/' in req.full_url else resp)):
            lines = w.poll_once()
        self.assertEqual(len(lines), 1)

    def test_bom_and_bad_encoding_token(self):
        bom = self.dir / 'bom'
        bom.write_bytes(b'\xef\xbb\xbf' + RAW_TOKEN.encode())
        self.assertEqual(mcp_client.load_token(str(bom)), RAW_TOKEN)
        bad = self.dir / 'bad'
        bad.write_bytes(b'\xff\xfe\x00\x80' + RAW_TOKEN.encode())
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            mcp_client.load_token(str(bad))
        self.assertNotIn(RAW_TOKEN, err.getvalue())


class WatcherTests(Base):
    def test_first_run_backlog(self):
        errors = [err_item(1), err_item(2), err_item(3)]
        with mock.patch(URLOPEN, side_effect=self.route(errors=errors)):
            self.assertEqual(self.watcher().poll_once(), ['BACKLOG n=3'])
            self.assertTrue(self.state.exists())
            self.assertEqual(self.watcher().poll_once(), [])
        self.assertEqual(set(json.loads(self.state.read_text())) - {'_seen'}, {'1', '2', '3'})

    def test_new_error_after_first_run(self):
        w = self.watcher()
        with mock.patch(URLOPEN, side_effect=self.route(errors=[err_item(1)])):
            w.poll_once()
        with mock.patch(URLOPEN, side_effect=self.route(errors=[err_item(1), err_item(9)])):
            lines = w.poll_once()
        self.assertEqual(len(lines), 1)
        self.assertIn('id=9', lines[0])

    def test_site_down_after_two_failures_and_up(self):
        w = self.watcher()
        with mock.patch(URLOPEN, side_effect=self.route(health=urllib.error.URLError('x'))):
            self.assertEqual(w.poll_once(), [])
            self.assertEqual(w.poll_once(), ['SITE_DOWN'])
            self.assertEqual(w.poll_once(), [])
        with mock.patch(URLOPEN, side_effect=self.route()):
            self.assertIn('SITE_UP', w.poll_once())

    def test_mcp_unavailable_variants(self):
        for outcome, status in [(http_error(401), '401'), (http_error(403), '403'),
                                (http_error(502), '502'), (urllib.error.URLError('x'), 'network')]:
            with self.subTest(status=status):
                w = self.watcher()
                with mock.patch(URLOPEN, side_effect=self.route(mcp=outcome)):
                    self.assertEqual(w.poll_once(), [])
                    self.assertEqual(w.poll_once(), [f'MCP_UNAVAILABLE status={status}'])
                    self.assertEqual(w.poll_once(), [])
                with mock.patch(URLOPEN, side_effect=self.route()):
                    self.assertIn('MCP_OK', w.poll_once())

    def test_request_shape(self):
        seen = []

        def fake(req, timeout=None):
            seen.append(req)
            return FakeResp({'status': 'ok'} if '/healthz/' in req.full_url else rpc_result({'errors': []}))
        with mock.patch(URLOPEN, side_effect=fake):
            self.watcher().poll_once()
        urls = [r.full_url for r in seen]
        self.assertIn('https://site.test/healthz/', urls)
        post = [r for r in seen if r.full_url == 'https://site.test/mcp/'][0]
        self.assertEqual(post.get_header('Authorization'), f'Bearer {RAW_TOKEN}')
        self.assertEqual(post.get_header('Content-type'), 'application/json')
        self.assertEqual(post.get_header('Accept'), 'application/json, text/event-stream')
        body = json.loads(post.data)
        self.assertEqual(body['method'], 'tools/call')
        self.assertEqual(body['params']['name'], 'list_errors')

    def test_token_never_printed(self):
        out, err = io.StringIO(), io.StringIO()
        outcomes = [None, http_error(401), urllib.error.URLError(RAW_TOKEN), http_error(502)]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            for mcp in outcomes:
                with mock.patch(URLOPEN, side_effect=self.route(errors=[err_item(1)], mcp=mcp)):
                    mcp_client.main(['--url', 'https://site.test', '--token-file', str(self.token_file),
                                     'watch', '--once', '--state', str(self.state)])
                    mcp_client.main(['--url', 'https://site.test', '--token-file', str(self.token_file),
                                     'watch', '--once', '--state', str(self.state)])
            with self.assertRaises(SystemExit):
                mcp_client.load_token(str(self.dir / 'missing'))
        self.assertNotIn(RAW_TOKEN, out.getvalue() + err.getvalue())

    def test_load_token_errors(self):
        empty = self.dir / 'empty'
        empty.write_text('  \n')
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            mcp_client.load_token(str(empty))
        self.assertTrue(err.getvalue())
        self.assertEqual(mcp_client.load_token(str(self.token_file)), RAW_TOKEN)


class CallTests(Base):
    def run_main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = mcp_client.main(['--url', 'https://site.test', '--token-file', str(self.token_file),
                                        *args]) or 0
            except SystemExit as exc:
                code = exc.code or 0
        return code, out.getvalue(), err.getvalue()

    def test_call_action_requires_flag(self):
        with mock.patch(URLOPEN) as urlopen:
            code, out, err = self.run_main('call', 'resolve_error', '{"id":1}')
            self.assertNotEqual(code, 0)
            urlopen.assert_not_called()
            self.assertTrue(err)
        with mock.patch(URLOPEN, return_value=FakeResp(rpc_result({'ok': True}))) as urlopen:
            code, out, err = self.run_main('call', '--allow-action', 'resolve_error', '{"id":1}')
            self.assertEqual(code, 0)
            urlopen.assert_called_once()

    def test_action_tools_match_registry(self):
        from ops.mcp import load_tools
        from ops.mcp.registry import TOOLS
        load_tools()
        self.assertEqual(mcp_client.ACTION_TOOLS, {n for n, s in TOOLS.items() if s.action})

    def test_no_auth_call_skips_token_and_header(self):
        missing = self.dir / 'missing-token'
        out, err = io.StringIO(), io.StringIO()
        with mock.patch(URLOPEN, return_value=FakeResp(rpc_result({'ok': True}))) as urlopen, \
                mock.patch('ops.mcp_client.load_token', side_effect=AssertionError('read')) as load, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = mcp_client.main(['--url', 'https://site.test', '--token-file', str(missing),
                                    '--no-auth', 'call', 'site_health'])
        self.assertEqual(code, 0)
        load.assert_not_called()
        req = urlopen.call_args[0][0]
        self.assertIsNone(req.get_header('Authorization'))
        self.assertEqual(req.get_header('Content-type'), 'application/json')
        self.assertEqual(json.loads(out.getvalue()), {'ok': True})

    def test_no_auth_action_still_needs_flag(self):
        with mock.patch(URLOPEN) as urlopen:
            code, _, err = self.run_main('--no-auth', 'call', 'send_report', '{"text": "x"}')
        self.assertNotEqual(code, 0)
        urlopen.assert_not_called()
        self.assertIn('--allow-action', err)

    def test_no_auth_watch_without_token_file(self):
        seen = []

        def fake(req, timeout=None):
            seen.append(req)
            return FakeResp({'status': 'ok'} if '/healthz/' in req.full_url else rpc_result({'errors': []}))
        with mock.patch(URLOPEN, side_effect=fake), contextlib.redirect_stdout(io.StringIO()):
            code = mcp_client.main(['--url', 'https://site.test', '--no-auth',
                                    '--token-file', str(self.dir / 'missing-token'),
                                    'watch', '--once', '--state', str(self.state)])
        self.assertEqual(code, 0)
        post = [r for r in seen if r.full_url == 'https://site.test/mcp/'][0]
        self.assertIsNone(post.get_header('Authorization'))

    def test_call_prints_structured_content(self):
        with mock.patch(URLOPEN, return_value=FakeResp(rpc_result({'id': 5, 'a': 'б'}))) as urlopen:
            code, out, err = self.run_main('call', 'get_error', '{"id": 5}')
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {'id': 5, 'a': 'б'})
        body = json.loads(urlopen.call_args[0][0].data)
        self.assertEqual(body['params'], {'name': 'get_error', 'arguments': {'id': 5}})

    def test_call_is_error(self):
        resp = rpc_result({}, is_error=True, text='Ошибка не найдена')
        resp['result'].pop('structuredContent')
        with mock.patch(URLOPEN, return_value=FakeResp(resp)):
            code, out, err = self.run_main('call', 'get_error', '{"id": 5}')
        self.assertEqual(code, 1)
        self.assertEqual(out, '')
        self.assertIn('Ошибка не найдена', err)

    def test_call_non_dict_result(self):
        for payload in ({'jsonrpc': '2.0', 'id': 1, 'result': [1, 2]},
                        {'jsonrpc': '2.0', 'id': 1, 'result': 'text'}):
            with self.subTest(payload=payload), mock.patch(URLOPEN, return_value=FakeResp(payload)):
                code, out, err = self.run_main('call', 'get_error', '{"id": 5}')
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(out), payload['result'])

    def test_call_non_list_content_is_error(self):
        resp = {'jsonrpc': '2.0', 'id': 1, 'result': {'isError': True, 'content': 'oops'}}
        with mock.patch(URLOPEN, return_value=FakeResp(resp)):
            code, out, err = self.run_main('call', 'get_error', '{"id": 5}')
        self.assertEqual(code, 1)
        self.assertNotIn('Traceback', err)

    def test_watcher_error_printed_once_per_streak(self):
        out = io.StringIO()
        polls = [RuntimeError('a'), RuntimeError('b'), [], RuntimeError('c')]

        def fake_poll(self):
            item = polls.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
        with contextlib.redirect_stdout(out), \
                mock.patch.object(mcp_client.Watcher, 'poll_once', fake_poll), \
                mock.patch('ops.mcp_client.time.sleep', side_effect=[None, None, None, KeyboardInterrupt]):
            mcp_client.main(['--url', 'https://site.test', '--token-file', str(self.token_file),
                             'watch', '--state', str(self.state)])
        self.assertEqual(out.getvalue().splitlines(),
                         ['WATCHER_ERROR type=RuntimeError', 'WATCHER_ERROR type=RuntimeError'])

    def test_save_state_removes_tmp_on_replace_failure(self):
        target = str(self.state)
        with mock.patch('ops.mcp_client.os.replace', side_effect=OSError('x')):
            with self.assertRaises(OSError):
                mcp_client._save_state(target, {'a': 1})
        self.assertFalse(os.path.exists(target + '.tmp'))

    def test_call_bad_json_args(self):
        with mock.patch(URLOPEN) as urlopen:
            code, _, _ = self.run_main('call', 'get_error', '{bad')
        self.assertNotEqual(code, 0)
        urlopen.assert_not_called()


class StaticTests(SimpleTestCase):
    def test_module_has_no_django_import(self):
        tree = ast.parse(Path(mcp_client.__file__).read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or '']
            for name in names:
                self.assertNotIn(name.split('.')[0], {'django', 'ops', 'cargo', 'myprofile', 'tgbot', 'payments'})

    def test_defaults(self):
        self.assertEqual(mcp_client.DEFAULT_URL, 'https://cargointer.kz')
        self.assertTrue(mcp_client.DEFAULT_TOKEN_FILE.endswith(os.path.join('.intercargo', 'mcp-token')))
