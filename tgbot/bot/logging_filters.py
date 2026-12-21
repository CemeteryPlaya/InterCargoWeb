"""Фильтры логов бота."""
import logging
import time


class TransientPollingFilter(logging.Filter):
    """Краткий сбой getUpdates (502, обрыв сети) — WARNING, долгий — ERROR.

    aiogram сам повторяет запрос с паузой, поэтому одиночный сбой Telegram реагировать не
    требует. Если связи нет дольше OUTAGE_ALERT_SEC — это уже авария, уровень не меняется.
    Прочие ошибки (Conflict, Unauthorized и т.п.) остаются ERROR.
    Ставится на логгер 'aiogram.dispatcher' (run_bot): фильтр логгера срабатывает до обработчиков.
    """

    TRANSIENT = ('TelegramServerError', 'TelegramNetworkError')
    OUTAGE_ALERT_SEC = 300
    # Больше request_timeout aiogram (60 + 30 с): более редкие сбои — это разные сбои
    NEW_OUTAGE_GAP_SEC = 180

    def __init__(self):
        super().__init__()
        self._started = None
        self._last = None

    def filter(self, record):
        if not str(record.msg).startswith('Failed to fetch updates'):
            return True
        if not record.args or record.args[0] not in self.TRANSIENT:
            return True
        now = time.monotonic()
        if self._last is None or now - self._last > self.NEW_OUTAGE_GAP_SEC:
            self._started = now
        self._last = now
        if now - self._started < self.OUTAGE_ALERT_SEC:
            record.levelno, record.levelname = logging.WARNING, 'WARNING'
        return True
