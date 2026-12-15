from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase

from cargo.env_config import database_config, static_root

BASE = Path('/tmp/base')


class DatabaseConfigTests(SimpleTestCase):
    def test_default_is_postgresql(self):
        env = {'DB_NAME': 'n', 'DB_USER': 'u', 'DB_PASSWORD': 'p',
               'DB_HOST': 'h', 'DB_PORT': '5432'}
        d = database_config(env, BASE)['default']
        self.assertEqual(d['ENGINE'], 'django.db.backends.postgresql')
        self.assertEqual((d['NAME'], d['USER'], d['PASSWORD'], d['HOST'], d['PORT']),
                         ('n', 'u', 'p', 'h', '5432'))
        self.assertEqual(d['CONN_MAX_AGE'], 60)
        self.assertIs(d['CONN_HEALTH_CHECKS'], True)
        self.assertEqual(database_config({}, BASE)['default']['ENGINE'],
                         'django.db.backends.postgresql')

    def test_explicit_postgresql_case_insensitive(self):
        d = database_config({'DB_ENGINE': ' PostgreSQL '}, BASE)['default']
        self.assertEqual(d['ENGINE'], 'django.db.backends.postgresql')

    def test_sqlite(self):
        d = database_config({'DB_ENGINE': 'sqlite'}, BASE)['default']
        self.assertEqual(d['ENGINE'], 'django.db.backends.sqlite3')
        self.assertEqual(d['NAME'], BASE / 'db.sqlite3')
        self.assertEqual(d['OPTIONS'], {'timeout': 30})

    def test_unknown_engine_raises(self):
        with self.assertRaisesMessage(ImproperlyConfigured, 'DB_ENGINE'):
            database_config({'DB_ENGINE': 'mysql'}, BASE)


class StaticRootTests(SimpleTestCase):
    def test_static_root_default(self):
        self.assertEqual(static_root({}), '/var/www/cargointer/static')
        self.assertEqual(static_root({'STATIC_ROOT': ''}), '/var/www/cargointer/static')

    def test_static_root_from_env(self):
        self.assertEqual(static_root({'STATIC_ROOT': '/srv/x/static'}), '/srv/x/static')


class QClusterTests(SimpleTestCase):
    def test_q_cluster_queue_limit_equals_workers(self):
        import cargo.settings as prod
        self.assertEqual(prod.Q_CLUSTER['queue_limit'], prod.Q_CLUSTER['workers'])
        self.assertEqual(prod.Q_CLUSTER['workers'], 2)
