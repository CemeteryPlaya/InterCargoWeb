import copy
import logging
import logging.config
import queue
import sys
from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import path
from django.utils import timezone

from ops import errors
from ops.logging_handler import ErrorEventHandler
from ops.models import ErrorEvent


def base(**kw):
    p = dict(logger='myprofile.x', level='ERROR', exc_type='ValueError', message='boom',
             location='myprofile/x.py:10', path='', traceback='tb', process='web')
    p.update(kw)
    return p


class FakeFrameRecord:
    pass


def make_record(name='myprofile.x', exc=True, msg='boom'):
    exc_info = None
    if exc:
        try:
            raise ValueError('bad')
        except ValueError:
            exc_info = sys.exc_info()
    return logging.LogRecord(name, logging.ERROR, __file__, 1, msg, None, exc_info)


class FingerprintTests(SimpleTestCase):
    def test_fingerprint_same_for_same_location(self):
        self.assertEqual(errors.fingerprint(base(message='a')), errors.fingerprint(base(message='b')))
        self.assertNotEqual(errors.fingerprint(base()), errors.fingerprint(base(location='x.py:1')))

    def test_fingerprint_message_normalized(self):
        a = errors.fingerprint(base(exc_type='', message='чек 123 не найден'))
        b = errors.fingerprint(base(exc_type='', message='чек 456 не найден'))
        self.assertEqual(a, b)
        q1 = base(logger='django-q', exc_type='', message="Failed 'app.tasks.job' (alpha-bravo-charlie) - boom")
        q2 = base(logger='django-q', exc_type='', message="Failed 'app.tasks.job' (delta-echo-fox) - boom")
        self.assertEqual(errors.fingerprint(q1), errors.fingerprint(q2))

    def test_location_relative_to_base_dir(self):
        base_dir = settings.BASE_DIR
        ns_app = {'__name__': 'x'}
        ns_lib = {'__name__': 'y'}
        app_file = str(base_dir / 'myprofile' / 'x.py')
        lib_file = str(base_dir / '.venv' / 'lib' / 'site-packages' / 'django' / 'y.py')
        exec(compile('\n\ndef boom():\n    raise ValueError("x")\n', app_file, 'exec'), ns_app)
        exec(compile('def call(f):\n    f()\n', lib_file, 'exec'), ns_lib)
        try:
            ns_lib['call'](ns_app['boom'])
        except ValueError:
            exc_info = sys.exc_info()
        rec = logging.LogRecord('myprofile.x', logging.ERROR, lib_file, 1, 'm', None, exc_info)
        payload = errors.payload_from_record(rec)
        self.assertEqual(payload['location'], 'myprofile/x.py:4')

    def test_payload_basic_and_no_exc(self):
        payload = errors.payload_from_record(make_record(exc=False, msg='line1\nline2'))
        self.assertEqual(payload['message'], 'line1')
        self.assertEqual(payload['exc_type'], '')
        self.assertTrue(payload['location'].startswith('ops/tests/test_errors.py:'))

    def test_payload_path_from_request(self):
        rec = make_record()
        rec.request = RequestFactory().get('/some/path/')
        self.assertEqual(errors.payload_from_record(rec)['path'], '/some/path/')

    def test_current_process(self):
        cp = errors.current_process
        self.assertEqual(cp(['manage.py', 'qcluster']), 'qcluster')
        self.assertEqual(cp(['manage.py', 'run_bot']), 'bot')
        self.assertEqual(cp(['gunicorn', 'cargo.wsgi']), 'web')
        self.assertEqual(cp(['manage.py', 'runserver']), 'web')
        self.assertEqual(cp(['manage.py', 'shell']), 'other')


class RecordTests(TestCase):
    def test_record_new_alerts(self):
        ev, alert = errors.record(base())
        self.assertTrue(alert)
        self.assertEqual((ev.count, ev.count_at_last_alert), (1, 1))
        self.assertIsNotNone(ev.last_alert_at)

    def test_record_no_recipients_still_sets_last_alert_at(self):
        ev, _ = errors.record(base())
        ErrorEvent.objects.filter(pk=ev.pk).update(last_alert_at=None)
        _, alert = errors.record(base())
        self.assertTrue(alert)
        self.assertIsNotNone(ErrorEvent.objects.get(pk=ev.pk).last_alert_at)

    def test_record_repeat_within_6h_no_alert(self):
        errors.record(base())
        ev, alert = errors.record(base())
        self.assertFalse(alert)
        self.assertEqual(ev.count, 2)
        self.assertEqual(ev.repeats, 1)

    def test_record_after_6h_alerts(self):
        ev, _ = errors.record(base())
        ErrorEvent.objects.filter(pk=ev.pk).update(last_alert_at=timezone.now() - timedelta(hours=7))
        ev, alert = errors.record(base())
        self.assertTrue(alert)
        self.assertEqual(ev.repeats, 1)
        self.assertEqual(ErrorEvent.objects.get(pk=ev.pk).count_at_last_alert, 2)

    def test_record_after_resolved_alerts(self):
        ev, _ = errors.record(base())
        ErrorEvent.objects.filter(pk=ev.pk).update(resolved_at=timezone.now())
        _, alert = errors.record(base())
        self.assertTrue(alert)
        self.assertIsNone(ErrorEvent.objects.get(pk=ev.pk).resolved_at)

    def test_two_repeats_after_resolve_one_alert(self):
        ev, _ = errors.record(base())
        ErrorEvent.objects.filter(pk=ev.pk).update(resolved_at=timezone.now())
        _, first = errors.record(base())
        _, second = errors.record(base())
        self.assertEqual((first, second), (True, False))

    def test_storm_single_alert(self):
        alerts_count = sum(1 for _ in range(500) if errors.record(base())[1])
        self.assertEqual(alerts_count, 1)
        self.assertEqual(ErrorEvent.objects.get().count, 500)


@override_settings(OPS_ERROR_EVENTS_ENABLED=True, OPS_ERROR_EVENTS_SYNC=True)
class HandlerSyncTests(TestCase):
    def setUp(self):
        self.logger = logging.getLogger('myprofile.x')
        self.handler = ErrorEventHandler()
        self.logger.addHandler(self.handler)
        self.addCleanup(self.logger.removeHandler, self.handler)

    def _log(self):
        try:
            raise ValueError('bad')
        except ValueError:
            self.logger.error('boom', exc_info=True)

    def test_handler_end_to_end(self):
        with mock.patch('ops.alerts.send_alert') as send, \
                mock.patch('ops.alerts._bot_api_send', return_value=True):
            self._log()
            self._log()
        self.assertEqual(ErrorEvent.objects.count(), 1)
        self.assertEqual(ErrorEvent.objects.get().count, 2)
        self.assertEqual(send.call_count, 1)

    def test_ops_logger_ignored(self):
        lg = logging.getLogger('ops.thing')
        lg.addHandler(self.handler)
        self.addCleanup(lg.removeHandler, self.handler)
        lg.error('x')
        self.assertEqual(ErrorEvent.objects.count(), 0)

    @override_settings(OPS_ERROR_EVENTS_ENABLED=False)
    def test_disabled_setting_noop(self):
        self._log()
        self.assertEqual(ErrorEvent.objects.count(), 0)

    def test_emit_never_raises_sync(self):
        with mock.patch('ops.errors.record', side_effect=Exception('db down')):
            self._log()


@override_settings(OPS_ERROR_EVENTS_ENABLED=True, OPS_ERROR_EVENTS_SYNC=False)
class HandlerThreadTests(SimpleTestCase):
    def setUp(self):
        self.handler = ErrorEventHandler()

    def test_worker_thread_delivers(self):
        ev = mock.Mock()
        with mock.patch('ops.errors.record', return_value=(ev, True)) as rec, \
                mock.patch('ops.alerts.send_alert') as send:
            self.handler.emit(make_record())
            self.handler.flush()
        self.assertEqual(rec.call_count, 1)
        self.assertEqual(rec.call_args.args[0]['exc_type'], 'ValueError')
        send.assert_called_once_with(ev)

    def test_no_alert_when_record_false(self):
        with mock.patch('ops.errors.record', return_value=(mock.Mock(), False)), \
                mock.patch('ops.alerts.send_alert') as send:
            self.handler.emit(make_record())
            self.handler.flush()
        send.assert_not_called()

    def test_emit_never_raises(self):
        with mock.patch('ops.errors.record', side_effect=Exception('boom')):
            self.handler.emit(make_record())
            self.handler.flush()
        self.handler._ensure_worker()
        self.handler._queue = queue.Queue(maxsize=1)
        self.handler._queue.put('x')
        self.handler.emit(make_record())  # переполнена - тихо отбрасывается
        with mock.patch('ops.errors.payload_from_record', side_effect=Exception):
            self.handler.emit(make_record())

    def test_worker_restarted_after_pid_change(self):
        import os
        real = os.getpid()
        with mock.patch('ops.errors.record', return_value=(mock.Mock(), False)) as rec:
            self.handler.emit(make_record())
            self.handler.flush()
            first = self.handler._thread
            with mock.patch('os.getpid', return_value=real + 1):
                self.handler.emit(make_record())
                self.handler.flush()
            self.assertIsNot(first, self.handler._thread)
        self.assertEqual(rec.call_count, 2)


class LoggingConfigTests(SimpleTestCase):
    def test_logging_config_wires_handler(self):
        names = ['', 'django', 'django.request', 'django.security', 'django.server']
        saved = {n: (list(logging.getLogger(n).handlers), logging.getLogger(n).propagate,
                     logging.getLogger(n).level) for n in names}
        created = []
        try:
            logging.config.dictConfig(copy.deepcopy(settings.LOGGING))
            for n in names:
                created.extend(logging.getLogger(n).handlers)
            for n in ('', 'django', 'django.request'):
                self.assertTrue(
                    any(isinstance(h, ErrorEventHandler) for h in logging.getLogger(n).handlers), n)
        finally:
            for n, (handlers, prop, level) in saved.items():
                lg = logging.getLogger(n)
                lg.handlers[:] = handlers
                lg.propagate = prop
                lg.setLevel(level)
            for h in created:
                if h not in sum((v[0] for v in saved.values()), []):
                    h.close()


class RequestSurvivesTests(TestCase):
    @override_settings(OPS_ERROR_EVENTS_ENABLED=True, OPS_ERROR_EVENTS_SYNC=True)
    def test_logging_error_inside_view_unaffected(self):
        handler = ErrorEventHandler()
        lg = logging.getLogger('myprofile.y')
        lg.addHandler(handler)
        self.addCleanup(lg.removeHandler, handler)
        with mock.patch('ops.errors.record', side_effect=Exception('db down')):
            lg.error('in view')
        self.assertEqual(ErrorEvent.objects.count(), 0)


def logging_view(request):
    logging.getLogger('myprofile.view').error('in view', exc_info=True)
    return HttpResponse('fine')


urlpatterns = [path('boom-log/', logging_view)]


@override_settings(ROOT_URLCONF='ops.tests.test_errors', OPS_ERROR_EVENTS_ENABLED=True,
                   OPS_ERROR_EVENTS_SYNC=True)
class ViewLevelEmitTests(TestCase):
    def test_view_response_normal_when_record_raises(self):
        handler = ErrorEventHandler()
        lg = logging.getLogger('myprofile.view')
        lg.addHandler(handler)
        self.addCleanup(lg.removeHandler, handler)
        with mock.patch('ops.errors.record', side_effect=Exception('db down')):
            resp = self.client.get('/boom-log/')
        self.assertEqual((resp.status_code, resp.content), (200, b'fine'))


class FixRound1Tests(SimpleTestCase):
    def test_traceback_without_exc_info_uses_multiline_message(self):
        rec = make_record(exc=False, msg='Failed task\nTraceback...\nValueError: x')
        p = errors.payload_from_record(rec)
        self.assertEqual(p['message'], 'Failed task')
        self.assertIn('ValueError: x', p['traceback'])

    def test_traceback_keeps_tail(self):
        rec = make_record(exc=False, msg='h\n' + 'a' * 300000 + 'END')
        p = errors.payload_from_record(rec)
        self.assertTrue(p['traceback'].startswith('…\n'))
        self.assertTrue(p['traceback'].endswith('END'))
        self.assertLessEqual(len(p['traceback']), 20003)

    def test_pseudo_filename_skipped(self):
        ns = {}
        exec(compile('def f():\n    raise ValueError(1)\n', '<string>', 'exec'), ns)
        try:
            ns['f']()
        except ValueError:
            exc_info = sys.exc_info()
        rec = logging.LogRecord('x', logging.ERROR, __file__, 7, 'm', None, exc_info)
        # внутри проекта есть только кадр этого теста
        self.assertTrue(errors.payload_from_record(rec)['location'].startswith('ops/tests/test_errors.py:'))

    def test_fingerprint_no_exc_ignores_args(self):
        def rec(arg):
            r = logging.LogRecord('django-q', logging.ERROR, __file__, 5, 'Failed %s here', (arg,), None)
            return errors.payload_from_record(r)
        a, b = rec('alice@example.com'), rec('totally-different-string')
        self.assertEqual(errors.fingerprint(a), errors.fingerprint(b))

    def test_sanitize_path(self):
        sp = errors.sanitize_path
        self.assertEqual(sp('/a/b/?token=zzz'), '/a/b/')
        self.assertEqual(sp('/x/abcdef1234567890abcd/'), '/x/#/')
        self.assertEqual(sp('/reset/anything/'), '/reset/#/')
        self.assertEqual(sp('/pvz/12/'), '/pvz/12/')

    def test_message_scrubbed(self):
        p = errors.payload_from_record(make_record(exc=False, msg='mail bob@gmail.com'))
        self.assertNotIn('bob@gmail.com', p['message'])

    @override_settings(OPS_ERROR_EVENTS_ENABLED=True, OPS_ERROR_EVENTS_SYNC=False)
    def test_slim_traceback_when_queue_long(self):
        h = ErrorEventHandler()
        q = h._ensure_worker()
        with mock.patch.object(q, 'qsize', return_value=501), \
                mock.patch.object(q, 'put_nowait') as put:
            rec = make_record(exc=False, msg='h\n' + 'a' * 10000)
            h.emit(rec)
        tb = put.call_args.args[0]['traceback']
        self.assertLessEqual(len(tb), 2002)
        self.assertTrue(tb.startswith('…\n'))
        self.assertTrue(tb.endswith('a' * 100))  # сохранён хвост, не голова
        self.assertNotIn('h\n', tb[:5])

    @override_settings(OPS_ERROR_EVENTS_ENABLED=True, OPS_ERROR_EVENTS_SYNC=False)
    def test_db_down_triggers_direct_alert(self):
        from django.db import OperationalError
        h = ErrorEventHandler()
        with mock.patch('ops.errors.record', side_effect=OperationalError('x')), \
                mock.patch('ops.alerts.send_db_down_alert') as down:
            h.emit(make_record())
            h.flush()
        down.assert_called_once_with('OperationalError', mock.ANY)

    @override_settings(OPS_ERROR_EVENTS_ENABLED=True, OPS_ERROR_EVENTS_SYNC=False)
    def test_worker_thread_has_busy_flag(self):
        seen = []
        h = ErrorEventHandler()

        def fake(payload):
            seen.append(getattr(h._local, 'busy', False))
            return mock.Mock(), False
        with mock.patch('ops.errors.record', side_effect=fake):
            h.emit(make_record())
            h.flush()
        self.assertEqual(seen, [True])
