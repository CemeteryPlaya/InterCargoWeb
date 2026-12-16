"""Проверка выката: идёт ли сессия прихода (спека autofix 5.7, R3).

Выход 0 — свободно (stdout пуст); 3 — занято, в stdout одна строка
«arrival_session_active id=<N>». Любой сбой (БД и прочее) — свободно: выход 0 и одна строка
в stderr (её пишет журнал выката). Вызывает deploy/lib/modes.sh (mode_auto).
"""
import sys

from django.core.management.base import BaseCommand

from ops.arrival import arrival_session_active

BUSY_EXIT = 3


class Command(BaseCommand):
    help = "Выкат: 0 — сессии прихода нет, 3 — идёт (одна строка arrival_session_active id=<N>)."

    def handle(self, *args, **opts):
        try:
            session_id = arrival_session_active()
        except Exception as exc:  # noqa: BLE001 — сбой проверки не должен останавливать выкат
            self.stderr.write(f"deploy_guard: проверка не выполнена ({type(exc).__name__}) — считаем свободно")
            return
        if session_id is None:
            return
        self.stdout.write(f"arrival_session_active id={session_id}")
        self.stdout.flush()
        sys.exit(BUSY_EXIT)
