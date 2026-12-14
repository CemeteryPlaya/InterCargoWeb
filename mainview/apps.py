import logging

from django.apps import AppConfig

logger = logging.getLogger(__name__)


class MainviewConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'mainview'
    verbose_name = 'Главная'

    def ready(self):
        from django.db.models.signals import post_migrate

        from . import checks  # noqa: F401 — регистрация системных проверок
        post_migrate.connect(seed_holiday_themes, sender=self)


def seed_holiday_themes(sender, using='default', **kwargs):
    """Создаёт выключенную тему «Новый год», только если в таблице нет ни одной темы.

    Удалённая или переименованная владельцем тема не возвращается, пока есть хоть одна тема.
    Никогда не ломает `migrate`: нет таблицы — молча выходит, ошибка БД — пишется в лог.
    """
    from django.db import DatabaseError, connections, transaction

    from mainview.holiday import NEW_YEAR_DEFAULTS
    from mainview.models import HolidayTheme

    connection = connections[using]
    if HolidayTheme._meta.db_table not in connection.introspection.table_names():
        return
    if HolidayTheme.objects.using(using).exists():
        return
    try:
        with transaction.atomic(using=using):
            HolidayTheme.objects.using(using).create(**NEW_YEAR_DEFAULTS)
    except DatabaseError as exc:
        logger.warning('Не удалось создать начальную праздничную тему: %s', exc)
