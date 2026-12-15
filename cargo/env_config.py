"""Настройки, зависящие от окружения (БД, STATIC_ROOT): чистые функции для тестов."""
from pathlib import Path
from typing import Mapping

from django.core.exceptions import ImproperlyConfigured

DEFAULT_STATIC_ROOT = '/var/www/cargointer/static'


def database_config(environ: Mapping[str, str], base_dir: Path) -> dict:
    """Значение для DATABASES. DB_ENGINE: postgresql (по умолчанию) или sqlite."""
    engine = (environ.get('DB_ENGINE') or 'postgresql').strip().lower()
    if engine == 'postgresql':
        return {
            'default': {
                'ENGINE': 'django.db.backends.postgresql',
                'NAME': environ.get('DB_NAME'),
                'USER': environ.get('DB_USER'),
                'PASSWORD': environ.get('DB_PASSWORD'),
                'HOST': environ.get('DB_HOST'),
                'PORT': environ.get('DB_PORT'),
                'CONN_MAX_AGE': 60,
                'CONN_HEALTH_CHECKS': True,
            }
        }
    if engine == 'sqlite':
        return {
            'default': {
                'ENGINE': 'django.db.backends.sqlite3',
                'NAME': Path(base_dir) / 'db.sqlite3',
                'OPTIONS': {'timeout': 30},
            }
        }
    raise ImproperlyConfigured(
        "DB_ENGINE должен быть 'postgresql' или 'sqlite', получено: %r" % engine
    )


def static_root(environ: Mapping[str, str]) -> str:
    """STATIC_ROOT из окружения; пустое значение = путь по умолчанию."""
    return environ.get('STATIC_ROOT') or DEFAULT_STATIC_ROOT
