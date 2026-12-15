import json
import os
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from django_q.models import Failure, Schedule, Success

from ops.mcp.protocol import handle_message
from ops.mcp.registry import ToolContext
from ops.models import ErrorEvent
from tgbot.models import TelegramNotification

CTX = ToolContext(token=None, user=None)


def call(name, **arguments):
    resp = handle_message({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                           'params': {'name': name, 'arguments': arguments}}, CTX)
    return resp['result']


def make_error(fp, **kw):
    data = dict(fingerprint=fp, logger='x', level='ERROR', exc_type='ValueError',
                message='boom', location='a.py:1', path='/p/', traceback='TB-TEXT')
    data.update(kw)
    return ErrorEvent.objects.create(**data)


class SiteHealthTests(TestCase):
    def test_shape_and_no_secrets(self):
        res = call('site_health')
        self.assertFalse(res['isError'])
        data = res['structuredContent']
        for key in ('version', 'debug', 'checks', 'qcluster', 'bot', 'open_errors_24h', 'payments'):
            self.assertIn(key, data)
        self.assertEqual(set(data['payments']), {'halyk', 'freedom'})
        self.assertIn('enabled', data['payments']['halyk'])
        self.assertNotIn(settings.SECRET_KEY, res['content'][0]['text'])

    def test_checks_failure_is_string(self):
        with mock.patch('ops.mcp.tools_read.run_checks', side_effect=Exception('x')):
            res = call('site_health')
        self.assertFalse(res['isError'])
        self.assertIsInstance(res['structuredContent']['checks'], str)

    def test_qcluster_alive(self):
        Schedule.objects.create(func='math.floor', name='s1', args='1.5')
        data = call('site_health')['structuredContent']
        self.assertFalse(data['qcluster']['alive'])
        Success.objects.create(id='sid0', name='n', func='f', started=timezone.now(), stopped=timezone.now(), success=True)
        data = call('site_health')['structuredContent']
        self.assertTrue(data['qcluster']['alive'])
        self.assertIsNotNone(data['qcluster']['last_success_at'])

    def test_bot_stuck_and_errors_24h(self):
        user = get_user_model().objects.create_user('u1', password='x')
        n = TelegramNotification.objects.create(user=user, title='t', message='m')
        TelegramNotification.objects.filter(pk=n.pk).update(created_at=timezone.now() - timedelta(minutes=30))
        TelegramNotification.objects.create(user=user, title='t', message='m')
        TelegramNotification.objects.create(user=user, title='t', message='m', is_sent=True,
                                            sent_at=timezone.now())
        make_error('e1')
        data = call('site_health')['structuredContent']
        self.assertEqual(data['bot']['stuck'], 1)
        self.assertIsNotNone(data['bot']['last_sent_at'])
        self.assertEqual(data['open_errors_24h'], 1)


class ErrorToolsTests(TestCase):
    def test_list_errors_default_open_sorted_untrusted(self):
        now = timezone.now()
        make_error('a', last_seen=now - timedelta(hours=1))
        make_error('b', last_seen=now)
        make_error('c', last_alert_at=now - timedelta(days=1), last_seen=now - timedelta(days=2))
        make_error('d', resolved_at=now)
        items = call('list_errors')['structuredContent']['errors']
        self.assertEqual([i['fingerprint'] for i in items], ['c', 'b', 'a'])
        first = items[0]
        self.assertNotIn('traceback', first)
        self.assertNotIn('message', first)
        self.assertNotIn('path', first)
        self.assertEqual(first['untrusted'], {'message': 'boom', 'path': '/p/'})
        for key in ('id', 'process', 'count', 'first_seen', 'last_seen', 'resolved_at', 'last_alert_at',
                    'exc_type', 'location', 'logger', 'level'):
            self.assertIn(key, first)
        allitems = call('list_errors', status='all')['structuredContent']['errors']
        self.assertEqual(len(allitems), 4)

    def test_limit_capped_and_since(self):
        for i in range(55):
            make_error(f'f{i}')
        self.assertEqual(len(call('list_errors', limit=500)['structuredContent']['errors']), 50)
        old = timezone.now() - timedelta(days=3)
        ErrorEvent.objects.filter(fingerprint='f0').update(last_seen=old)
        since = (timezone.now() - timedelta(days=1)).isoformat()
        self.assertEqual(len(call('list_errors', since=since, limit=50)['structuredContent']['errors']), 50)
        self.assertEqual(len(call('list_errors', since=since, limit=1)['structuredContent']['errors']), 1)

    def test_bad_since_is_error(self):
        res = call('list_errors', since='yesterday-ish')
        self.assertTrue(res['isError'])

    def test_get_error(self):
        e = make_error('g')
        data = call('get_error', id=e.pk)['structuredContent']
        self.assertEqual(data['untrusted']['traceback'], 'TB-TEXT')
        self.assertEqual(data['untrusted']['message'], 'boom')
        self.assertEqual(data['untrusted']['path'], '/p/')
        self.assertTrue(call('get_error', id=99999)['isError'])


class ReadLogTests(TestCase):
    def test_read_log_tail_large_and_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            with override_settings(LOG_DIR=Path(tmp)):
                self.assertEqual(call('read_log')['structuredContent'], {'untrusted': {'lines': []}})
                body = b''.join(
                    b'[2026-01-01] ' + (b'ERROR' if i % 10 == 0 else b'WARNING') + b' x line %d \xff\xfe\n' % i
                    for i in range(100000))
                self.assertGreater(len(body), 3 * 1024 * 1024)
                Path(tmp, 'django.log').write_bytes(body)
                lines = call('read_log', lines=5)['structuredContent']['untrusted']['lines']
                self.assertEqual(len(lines), 5)
                self.assertIn('line 99999', lines[-1])
                self.assertEqual(len(call('read_log', lines=9999)['structuredContent']['untrusted']['lines']), 500)
                errs = call('read_log', lines=3, level='ERROR')['structuredContent']['untrusted']['lines']
                self.assertEqual(len(errs), 3)
                self.assertTrue(all(' ERROR ' in line for line in errs))
                self.assertIn('line 99990', errs[-1])
                found = call('read_log', lines=10, contains='line 123 ')['structuredContent']['untrusted']['lines']
                self.assertEqual(len(found), 1)

    def test_scrub_before_truncate_and_contains_after_scrub_and_level_min(self):
        with tempfile.TemporaryDirectory() as tmp, override_settings(LOG_DIR=Path(tmp)), \
                mock.patch.dict(os.environ, {'MY_API_KEY': 'supersecretvalue123'}):
            long_line = 'ERROR ' + 'x' * 1990 + ' supersecretvalue123'
            Path(tmp, 'django.log').write_text(
                long_line + '\n[t] CRITICAL  boom \n[t] WARNING w supersecretvalue123 \n', encoding='utf-8')
            text = json.dumps(call('read_log')['structuredContent'])
            self.assertNotIn('supersecretvalue', text)
            self.assertNotIn('supersecretva', text)
            found = call('read_log', contains='supersecretvalue123')['structuredContent']['untrusted']['lines']
            self.assertEqual(found, [])
            lines = call('read_log', level='ERROR')['structuredContent']['untrusted']['lines']
            self.assertTrue(any('CRITICAL' in x for x in lines))
            self.assertFalse(any('WARNING' in x for x in lines))
            self.assertTrue(call('read_log', level='LOUD')['isError'])

    def test_secret_scrubbed(self):
        with tempfile.TemporaryDirectory() as tmp, override_settings(LOG_DIR=Path(tmp)), \
                mock.patch.dict(os.environ, {'MY_API_KEY': 'supersecretvalue123'}):
            Path(tmp, 'django.log').write_text('ERROR got supersecretvalue123 here\n', encoding='utf-8')
            text = json.dumps(call('read_log')['structuredContent'])
            self.assertNotIn('supersecretvalue123', text)
            self.assertIn('***', text)


class BackgroundTasksTests(TestCase):
    def test_background_tasks(self):
        Schedule.objects.create(func='math.floor', name='sched', args='1.5', next_run=timezone.now())
        now = timezone.now()
        for i in range(12):
            Success.objects.create(id=f'sid{i}', name=f's{i}', func=f'ok.{i}', started=now, stopped=now, success=True)
        Failure.objects.create(id='fid0', name='f', func='bad.func', started=now, stopped=now, success=False,
                               result='x' * 800)
        data = call('background_tasks')['structuredContent']
        self.assertEqual(data['schedules'][0]['func'], 'math.floor')
        self.assertEqual(data['schedules'][0]['name'], 'sched')
        self.assertIn('next_run', data['schedules'][0])
        self.assertEqual(len(data['successes']), 10)
        self.assertEqual(len(data['failures']), 1)
        fail = data['failures'][0]
        self.assertEqual(fail['func'], 'bad.func')
        self.assertEqual(len(fail['untrusted']['result']), 500)
