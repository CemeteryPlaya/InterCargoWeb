"""Обработчик логов: ERROR-записи всех процессов -> ErrorEvent (+ тревога).

Модуль импортируется при настройке LOGGING, до готовности приложений, поэтому
модели и ops.errors/ops.alerts импортируются лениво, внутри вызовов.
"""
import logging
import os
import queue
import sys
import threading
import time
import weakref

QUEUE_MAXSIZE = 1000
SLIM_QUEUE_SIZE = 500
SLIM_TRACEBACK = 2000


def _stderr(msg):
    try:
        print(f'ops.logging_handler: {msg}', file=sys.stderr)
    except Exception:  # noqa: S110
        pass


def _process(payload):
    from django.db import InterfaceError, OperationalError

    from ops import alerts, errors
    try:
        event, alert = errors.record(payload)
    except (OperationalError, InterfaceError) as exc:
        alerts.send_db_down_alert(type(exc).__name__, payload.get('process', 'other'))
        raise
    if alert:
        alerts.send_alert(event)


class ErrorEventHandler(logging.Handler):
    def __init__(self, level=logging.NOTSET):
        super().__init__(level)
        self._local = threading.local()
        self._state_lock = threading.Lock()
        self._pid = None
        self._queue = None
        self._thread = None
        if hasattr(os, 'register_at_fork'):
            ref = weakref.ref(self)

            def _reset_lock():
                handler = ref()
                if handler is not None:
                    handler._state_lock = threading.Lock()

            os.register_at_fork(after_in_child=_reset_lock)

    # --- worker ---
    def _worker(self, q):
        self._local.busy = True  # записи логгеров из самого воркера не порождают новых
        while True:
            payload = q.get()
            try:
                _process(payload)
            except Exception as exc:
                _stderr(f'worker failed: {type(exc).__name__}: {exc}')
            finally:
                try:
                    from django.db import connection
                    connection.close()
                except Exception:  # noqa: S110
                    pass
                q.task_done()

    def _ensure_worker(self):
        pid = os.getpid()
        if self._pid != pid or self._queue is None:
            with self._state_lock:
                if self._pid != pid or self._queue is None:
                    self._queue = queue.Queue(maxsize=QUEUE_MAXSIZE)
                    self._thread = threading.Thread(
                        target=self._worker, args=(self._queue,),
                        name='ops-error-events', daemon=True)
                    self._pid = pid
                    self._thread.start()
        return self._queue

    # --- API ---
    def emit(self, record):
        try:
            from django.conf import settings
            if not getattr(settings, 'OPS_ERROR_EVENTS_ENABLED', False):
                return
            if record.name == 'ops' or record.name.startswith('ops.'):
                return
            if getattr(self._local, 'busy', False):
                return
            self._local.busy = True
            try:
                from ops import errors
                payload = errors.payload_from_record(record)
                if getattr(settings, 'OPS_ERROR_EVENTS_SYNC', False):
                    _process(payload)
                else:
                    try:
                        q = self._ensure_worker()
                        if q.qsize() > SLIM_QUEUE_SIZE:
                            tb = payload['traceback']
                            if len(tb) > SLIM_TRACEBACK:
                                payload['traceback'] = '…\n' + tb[-SLIM_TRACEBACK:]
                        q.put_nowait(payload)
                    except queue.Full:
                        pass
            finally:
                self._local.busy = False
        except Exception as exc:
            _stderr(f'emit failed: {type(exc).__name__}: {exc}')

    def flush(self, timeout=5.0):
        q = self._queue
        if q is None:
            return
        deadline = time.monotonic() + timeout
        while q.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.01)
