"""Проверка выката: идёт ли сессия прихода (спека autofix 5.7, R3).

Выход 0 — свободно (stdout пуст); 3 — занято, в stdout одна строка
«arrival_session_active id=<N>»; 4 — сбой проверки (БД и прочее): в stdout одна строка
«guard_error <класс исключения>», в stderr — она же с пояснением. Исполнитель выката
(deploy/lib/modes.sh, mode_auto) считает любой код, кроме 0 и 3, «свободно» с записью в журнал
выката и строкой в итоговом сообщении.
"""
import sys

from django.core.management.base import BaseCommand

from ops.arrival import arrival_session_active

BUSY_EXIT = 3
ERROR_EXIT = 4


class Command(BaseCommand):
    help = "Выкат: 0 — сессии прихода нет, 3 — идёт (одна строка arrival_session_active id=<N>)."

    def handle(self, *args, **opts):
        try:
            session_id = arrival_session_active()
        except Exception as exc:  # noqa: BLE001 — сбой проверки не должен останавливать выкат
            name = type(exc).__name__
            self.stderr.write(f"deploy_guard: проверка не выполнена ({name})")
            self.stdout.write(f"guard_error {name}")
            self.stdout.flush()
            sys.exit(ERROR_EXIT)
        if session_id is None:
            return
        self.stdout.write(f"arrival_session_active id={session_id}")
        self.stdout.flush()
        sys.exit(BUSY_EXIT)
