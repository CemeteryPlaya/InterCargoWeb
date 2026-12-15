"""Тесты deploy/check_migrations.py.

CoreTests, CoreRepoTests, BootstrapRepoTests — без БД (работают под
settings_test): разбор отметок, проверки файлов в git, классификация операций
без SQL, серверный режим CLI, --list-local-apps/--check-packages.

PostgresTests, PostgresRepoTests — классификация с SQL и CI-режим CLI на
PostgreSQL; под SQLite пропускаются (skipUnless). Запуск (Docker):
    DJANGO_SETTINGS_MODULE=cargo.settings DB_ENGINE=postgresql DB_HOST=… \
    python manage.py test deploy.tests.test_check_migrations
"""

import contextlib
import importlib
import io
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
from unittest import mock, skipUnless

from django.apps import apps
from django.conf import settings
from django.db import connection, migrations, models
from django.db.migrations.graph import MigrationGraph
from django.db.migrations.recorder import MigrationRecorder
from django.db.migrations.state import ModelState, ProjectState
from django.test import SimpleTestCase, TransactionTestCase, override_settings

from deploy import check_migrations as cm


# ── операции в памяти ────────────────────────────────────────────────────────

def thing_state(extra_fields=(), options=None):
    """ProjectState с моделью cmtest.Thing (приложение не нужно)."""
    state = ProjectState()
    state.add_model(ModelState('cmtest', 'Thing', [
        ('id', models.AutoField(primary_key=True)),
        ('name', models.CharField(max_length=10)),
        ('note', models.CharField(null=True)),
        ('flag', models.BooleanField(default=False, db_default=False)),
        *extra_fields,
    ], options=options or {}))
    return state


# Заглушка соединения CI-режима: RunSQL/RunPython классифицируются без SQL,
# поэтому само соединение не используется (SQL-часть — Задача 5).
CI = mock.sentinel.ci_connection


def classify(op, state=None, **kwargs):
    from_state = state if state is not None else thing_state()
    to_state = from_state.clone()
    op.state_forwards('cmtest', to_state)
    return cm.classify_operation(op, 'cmtest', from_state, to_state, **kwargs)


def make_migration(name, operations):
    cls = type('Migration', (migrations.Migration,), {
        'operations': operations, 'dependencies': [],
    })
    return cls(name, 'cmtest')


# ── временное приложение в git ───────────────────────────────────────────────

APPS_PY = '''\
from django.apps import AppConfig


class CmtestConfig(AppConfig):
    name = 'cmtest'
    default_auto_field = 'django.db.models.AutoField'
'''

INITIAL = '''\
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True
    dependencies = []
    operations = [
        migrations.CreateModel(
            name='Thing',
            fields=[
                ('id', models.AutoField(primary_key=True)),
                ('name', models.CharField(max_length=10)),
                ('note', models.CharField(null=True)),
                ('flag', models.BooleanField(default=False, db_default=False)),
            ],
        ),
    ]
'''

REMOVE_NOTE = '''\
from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [('cmtest', '0001_initial')]
    operations = [migrations.RemoveField(model_name='thing', name='note')]
'''

RUNPYTHON_DATA = '''\
from django.db import migrations


def forwards(apps, schema_editor):
    raise AssertionError('RunPython must not be executed by the check')


class Migration(migrations.Migration):
    dependencies = [('cmtest', '0001_initial')]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
'''

SQUASHED = '''\
from django.db import migrations


class Migration(migrations.Migration):
    replaces = [('cmtest', '0002_remove_note')]
    dependencies = [('cmtest', '0001_initial')]
    operations = [migrations.RemoveField(model_name='thing', name='note')]
'''

APPROVALS_HEADER = (
    '# <app>.<migration> reviewed|destructive-ok <причина>\n'
)


def _rmtree(path):
    def retry(func, p, _exc):
        os.chmod(p, stat.S_IWRITE)
        func(p)
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=retry)
    else:  # pragma: no cover
        shutil.rmtree(path, onerror=retry)


class CmtestRepo:
    """Временный git-репозиторий с приложением cmtest."""

    def __init__(self, bootstrap=False):
        self.path = tempfile.mkdtemp(prefix='cmtest-')
        self.git('init', '-q')
        self.write('cmtest/__init__.py', '')
        self.write('cmtest/apps.py', APPS_PY)
        self.write('cmtest/models.py', '')
        self.write('cmtest/migrations/__init__.py', '')
        self.write('cmtest/migrations/0001_initial.py', INITIAL)
        self.write('deploy/migration_approvals.txt', APPROVALS_HEADER)
        if not bootstrap:
            # Граница поддерживаемых коммитов: файл есть — не бутстрап.
            self.write('myprofile/migrations/0001_initial.py', '# placeholder\n')

    def git(self, *args):
        result = subprocess.run(
            ['git', '-c', 'user.name=t', '-c', 'user.email=t@t',
             '-c', 'commit.gpgsign=false', '-c', 'core.autocrlf=false',
             '-C', self.path, *args],
            check=True, capture_output=True, text=True, encoding='utf-8',
        )
        return result.stdout.strip()

    def write(self, rel, text):
        full = os.path.join(self.path, *rel.split('/'))
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, 'w', encoding='utf-8', newline='\n') as fh:
            fh.write(text)

    def append(self, rel, text):
        full = os.path.join(self.path, *rel.split('/'))
        with open(full, 'a', encoding='utf-8', newline='\n') as fh:
            fh.write(text)

    def remove(self, rel):
        os.remove(os.path.join(self.path, *rel.split('/')))

    def commit(self, message):
        self.git('add', '-A')
        self.git('commit', '-q', '--allow-empty', '-m', message)
        return self.git('rev-parse', 'HEAD')

    def checkout(self, sha):
        self.git('checkout', '-q', sha)

    def cleanup(self):
        _rmtree(self.path)


def _purge_cmtest_modules():
    for name in list(sys.modules):
        if name == 'cmtest' or name.startswith('cmtest.'):
            del sys.modules[name]
    importlib.invalidate_caches()


class CmtestRepoMixin:
    bootstrap = False

    def setUp(self):
        super().setUp()
        _purge_cmtest_modules()
        self.repo = CmtestRepo(bootstrap=self.bootstrap)
        sys.path.append(self.repo.path)
        self._settings = override_settings(
            INSTALLED_APPS=[*settings.INSTALLED_APPS, 'cmtest'],
            MIGRATION_MODULES={
                **{a.label: None for a in apps.get_app_configs()},
                'cmtest': 'cmtest.migrations',
            },
        )
        self._settings.enable()

    def tearDown(self):
        self._settings.disable()
        if self.repo.path in sys.path:
            sys.path.remove(self.repo.path)
        _purge_cmtest_modules()
        self.repo.cleanup()
        super().tearDown()

    def run_main(self, *argv):
        """Настоящий main() с --repo; возвращает (код, stderr)."""
        importlib.invalidate_caches()
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = cm.main([*argv, '--repo', self.repo.path])
        return code, err.getvalue()

    def base_and_head_with_remove(self, approvals_line=None):
        base = self.repo.commit('base')
        self.repo.write('cmtest/migrations/0002_remove_note.py', REMOVE_NOTE)
        if approvals_line:
            self.repo.append('deploy/migration_approvals.txt', approvals_line)
        head = self.repo.commit('head')
        self.repo.checkout(head)
        return base, head


# ── тесты ─────────────────────────────────────────────────────────────────────

class CoreTests(SimpleTestCase):

    # отметки

    def test_parse_approvals_valid_and_invalid(self):
        text = textwrap.dedent('''\
            # комментарий: cmtest.0009_x reviewed не считается

            cmtest.0002_a reviewed индекс на маленькой таблице
            cmtest.0003_b destructive-ok колонка не читается с релиза 1.7
            cmtest.0004_c reviewed
            cmtest.0005_d approved что-то
            мусор
            cmtest.0006_e destructive-ok   \r
        ''')
        approvals, errors = cm.parse_approvals(text)
        self.assertEqual(
            approvals['cmtest.0002_a'],
            cm.Approval('reviewed', 'индекс на маленькой таблице'),
        )
        self.assertEqual(approvals['cmtest.0003_b'].kind, 'destructive-ok')
        self.assertNotIn('cmtest.0009_x', approvals)
        self.assertNotIn('cmtest.0004_c', approvals)
        self.assertNotIn('cmtest.0005_d', approvals)
        self.assertNotIn('cmtest.0006_e', approvals)
        self.assertEqual(len(errors), 4)
        joined = '\n'.join(errors)
        for lineno in ('5', '6', '7', '8'):
            self.assertIn(f'строка {lineno}', joined)

    def test_parse_approvals_later_line_wins(self):
        approvals, errors = cm.parse_approvals(
            'cmtest.0002_a reviewed сначала\n'
            'cmtest.0002_a destructive-ok потом с ручным шагом\n'
        )
        self.assertEqual(errors, [])
        self.assertEqual(approvals['cmtest.0002_a'].kind, 'destructive-ok')

    def test_parse_approvals_known_lines_not_reported(self):
        base = '# h\ncmtest.0002_a approved старая неверная\n'
        head = base + 'cmtest.0003_b reviewed\ncmtest.0004_c reviewed ок\n'
        known = cm.base_prefix_lines(base, head)
        self.assertEqual(known, frozenset({2}))
        approvals, errors = cm.parse_approvals(head, known_lines=known)
        self.assertEqual(len(errors), 1)
        self.assertIn('строка 3', errors[0])
        self.assertIn('cmtest.0004_c', approvals)
        self.assertNotIn('cmtest.0002_a', approvals)
        self.assertEqual(cm.base_prefix_lines(None, head), frozenset())

    def test_approvals_line_changed_is_error(self):
        base = '# шапка\ncmtest.0002_a reviewed причина\n'
        head = '# шапка\ncmtest.0002_a destructive-ok причина\n'
        self.assertTrue(cm.approvals_append_only(base, head))

    def test_approvals_line_deleted_is_error(self):
        base = 'cmtest.0002_a reviewed причина\ncmtest.0003_b reviewed ещё\n'
        head = 'cmtest.0003_b reviewed ещё\n'
        self.assertTrue(cm.approvals_append_only(base, head))
        self.assertTrue(cm.approvals_append_only(base, ''))

    def test_approvals_append_ok(self):
        base = '# шапка\ncmtest.0002_a reviewed причина\n'
        head = ('# шапка изменена\r\n\r\ncmtest.0002_a reviewed причина\r\n'
                'cmtest.0003_b destructive-ok одобрено после слияния\n')
        self.assertEqual(cm.approvals_append_only(base, head), [])
        self.assertEqual(cm.approvals_append_only(None, head), [])

    # RunSQL / RunPython

    def assertSqlClass(self, sql, expected_ci):
        """CI (есть connection) — expected_ci; сервер — то же для destructive,
        иначе unchecked (сервер перепроверяет только разрушающие)."""
        op = migrations.RunSQL(sql) if not isinstance(sql, migrations.RunSQL) else sql
        self.assertEqual(classify(op, connection=CI), expected_ci)
        expected_server = 'destructive' if expected_ci == 'destructive' else 'unchecked'
        self.assertEqual(classify(op), expected_server)

    def test_runsql_drop_is_destructive(self):
        for sql in ('DROP TABLE cmtest_thing',
                    'alter table cmtest_thing rename column a to b',
                    'TRUNCATE cmtest_thing'):
            with self.subTest(sql=sql):
                self.assertSqlClass(sql, 'destructive')

    def test_runsql_create_index_with_drop_reverse_is_review(self):
        op = migrations.RunSQL(
            sql='CREATE INDEX cmtest_thing_name ON cmtest_thing (name)',
            reverse_sql='DROP INDEX cmtest_thing_name',
        )
        self.assertSqlClass(op, 'review')

    def test_runsql_dropoff_point_column_not_drop(self):
        self.assertSqlClass(
            'UPDATE myprofile_receipt SET dropoff_point_id = NULL WHERE drop_flag',
            'review')

    def test_runsql_drop_inside_comment_or_literal_ignored(self):
        for sql in (
            'SELECT 1 -- DROP TABLE x\n',
            '/* drop table x */ SELECT 1',
            "UPDATE t SET note = 'please drop it'",
            "UPDATE t SET note = 'it''s a DROP'",
            "UPDATE t SET note = E'it\\'s a DROP'",
            "UPDATE t SET note = e'\\\\' -- drop\n",
            "CREATE FUNCTION f() RETURNS int AS $$ DROP TABLE x $$ LANGUAGE sql",
            "CREATE FUNCTION f() RETURNS int AS $body$ truncate x $body$ LANGUAGE sql",
            "SELECT 'rename' -- truncate\n/* rename */",
            'SELECT "it\'s" FROM t -- drop',
        ):
            with self.subTest(sql=sql):
                self.assertSqlClass(sql, 'review')
        for sql in (
            # Код после литерала и комментария всё равно проверяется.
            "SELECT 'x'; /* c */ DROP TABLE t",
            # E-строка с \' не «съедает» хвост, обычная строка после неё закрыта.
            "SELECT E'a\\'b', 'c'; TRUNCATE t",
            # Идентификатор в двойных кавычках копируется как есть: ' внутри
            # него не начинает литерал, а "drop" остаётся видимым.
            'ALTER TABLE "a\'b" DROP COLUMN c',
            'SELECT "drop" FROM t',
        ):
            with self.subTest(sql=sql):
                self.assertSqlClass(sql, 'destructive')

    def test_runsql_list_and_tuple_forms(self):
        cases = [
            (['SELECT 1', 'DROP TABLE x'], 'destructive'),
            (('SELECT 1', 'SELECT 2'), 'review'),
            ([('UPDATE t SET a = %s', [1]), ('TRUNCATE t', None)], 'destructive'),
            ([('SELECT %s', ['DROP'])], 'review'),  # параметры — не SQL
            ([['ALTER TABLE t RENAME TO u', None]], 'destructive'),
        ]
        for sql, expected in cases:
            with self.subTest(sql=sql):
                self.assertSqlClass(sql, expected)

    def test_runsql_alter_drop_column_with_reviewed_is_error(self):
        op = migrations.RunSQL('ALTER TABLE cmtest_thing DROP COLUMN note')
        self.assertSqlClass(op, 'destructive')
        approvals = {'cmtest.0002_x': cm.Approval('reviewed', 'смотрели')}
        for server in (False, True):
            findings = cm.evaluate(
                [('cmtest.0002_x', 'RunSQL', 'destructive')], approvals,
                manual_changed=True, server=server)
            self.assertEqual(len(findings), 1, server)
            self.assertIn('destructive-ok', findings[0].message)

    def test_runpython_not_executed_and_needs_review(self):
        calls = []

        def forwards(apps_, schema_editor):
            calls.append('forwards')

        def backwards(apps_, schema_editor):
            calls.append('backwards')

        op = migrations.RunPython(forwards, backwards)
        # CI: review, без отметки — ошибка, с reviewed — ок.
        verdict = classify(op, connection=CI)
        self.assertEqual(verdict, 'review')
        findings = cm.evaluate([('cmtest.0002_x', 'RunPython', verdict)], {},
                               manual_changed=False, server=False)
        self.assertEqual(len(findings), 1)
        ok = cm.evaluate([('cmtest.0002_x', 'RunPython', verdict)],
                         {'cmtest.0002_x': cm.Approval('reviewed', 'смотрели')},
                         manual_changed=False, server=False)
        self.assertEqual(ok, [])
        # Сервер: review не перепроверяется — unchecked, нарушений нет.
        server_verdict = classify(op)
        self.assertEqual(server_verdict, 'unchecked')
        self.assertEqual(cm.evaluate([('cmtest.0002_x', 'RunPython', server_verdict)],
                                     {}, manual_changed=False, server=True), [])
        # И через полный проход по миграции, в обоих режимах.
        for conn in (CI, None):
            cm.classify_migrations([make_migration('0002_x', [op])], thing_state(),
                                   connection=conn)
        self.assertEqual(calls, [])

    # разрушающие по типу и состоянию

    def test_destructive_by_type(self):
        ops = {
            'RemoveField': migrations.RemoveField('thing', 'note'),
            'DeleteModel': migrations.DeleteModel('Thing'),
            'RenameField': migrations.RenameField('thing', 'name', 'title'),
            'RenameModel': migrations.RenameModel('Thing', 'Item'),
            'AlterModelTable': migrations.AlterModelTable('thing', 'cmtest_items'),
            'AlterField null->not null': migrations.AlterField(
                'thing', 'note', models.CharField(null=False, default='')),
            'AlterField db_column': migrations.AlterField(
                'thing', 'name', models.CharField(max_length=10, db_column='nm')),
            'AddField bool default': migrations.AddField(
                'thing', 'active', models.BooleanField(default=False)),
        }
        for label, op in ops.items():
            with self.subTest(op=label):
                self.assertEqual(classify(op), 'destructive')

    def test_not_destructive_on_server_is_unchecked(self):
        for op in (
            migrations.AlterField('thing', 'name',
                                  models.CharField(max_length=20)),
            migrations.AlterField('thing', 'name',
                                  models.CharField(max_length=10, null=True)),
            migrations.AddField('thing', 'extra', models.CharField(null=True)),
            migrations.AddIndex('thing', models.Index(fields=['name'],
                                                      name='cmtest_name_idx')),
            migrations.AlterModelOptions('thing', {'ordering': ['name']}),
            migrations.CreateModel('Other', [('id', models.AutoField(primary_key=True))]),
        ):
            with self.subTest(op=op.describe()):
                self.assertEqual(classify(op), 'unchecked')

    def test_renamefield_with_db_column_still_destructive(self):
        state = thing_state([('code', models.CharField(max_length=5, db_column='c'))])
        op = migrations.RenameField('thing', 'code', 'code2')
        self.assertEqual(classify(op, state), 'destructive')

    def test_addfield_with_db_default_not_destructive(self):
        op = migrations.AddField(
            'thing', 'active', models.BooleanField(default=False, db_default=False))
        self.assertEqual(classify(op), 'unchecked')
        m2m = migrations.AddField('thing', 'tags', models.ManyToManyField('cmtest.Thing'))
        self.assertEqual(classify(m2m), 'unchecked')

    def test_addfield_not_null_on_new_model_expanding(self):
        state = thing_state()
        state.add_model(ModelState('cmtest', 'NewThing', [
            ('id', models.AutoField(primary_key=True))]))
        add = migrations.AddField('newthing', 'code', models.CharField(max_length=5))
        self.assertEqual(
            classify(add, state, new_models=frozenset({('cmtest', 'newthing')})),
            'expanding')
        self.assertEqual(classify(add, state), 'destructive')
        # Через полный проход: CreateModel и AddField в одном диапазоне.
        verdicts = cm.classify_migrations([
            make_migration('0002_new', [migrations.CreateModel(
                'NewThing', [('id', models.AutoField(primary_key=True))])]),
            make_migration('0003_code', [
                migrations.AddField('newthing', 'code',
                                    models.CharField(max_length=5)),
                migrations.RunSQL('DROP TABLE cmtest_newthing'),
            ]),
        ], thing_state())
        self.assertEqual([v[0] for v in verdicts],
                         ['cmtest.0002_new', 'cmtest.0003_code', 'cmtest.0003_code'])
        self.assertEqual(verdicts[1][2], 'expanding')
        # RunSQL над новой моделью — всё равно по тексту.
        self.assertEqual(verdicts[2][2], 'destructive')

    def test_second_migration_sees_state_after_first(self):
        verdicts = cm.classify_migrations([
            make_migration('0002_nullable', [migrations.AlterField(
                'thing', 'name', models.CharField(max_length=10, null=True))]),
            make_migration('0003_not_null', [migrations.AlterField(
                'thing', 'name', models.CharField(max_length=10))]),
        ], thing_state())
        self.assertEqual([v[2] for v in verdicts], ['unchecked', 'destructive'])

    # SeparateDatabaseAndState

    def test_separate_state_remove_nullable_ok(self):
        for name in ('note', 'flag'):  # null=True; db_default
            with self.subTest(field=name):
                op = migrations.SeparateDatabaseAndState(
                    state_operations=[migrations.RemoveField('thing', name)])
                self.assertEqual(classify(op), 'unchecked')
        nullable_model = ProjectState()
        nullable_model.add_model(ModelState('cmtest', 'Loose', [
            ('id', models.AutoField(primary_key=True)),
            ('a', models.CharField(null=True)),
            ('b', models.IntegerField(default=0, db_default=0)),
        ]))
        op = migrations.SeparateDatabaseAndState(
            state_operations=[migrations.DeleteModel('Loose')])
        self.assertEqual(classify(op, nullable_model), 'unchecked')

    def test_separate_state_remove_not_null_forbidden_even_with_approval(self):
        for state_op in (migrations.RemoveField('thing', 'name'),
                         migrations.DeleteModel('Thing')):
            with self.subTest(op=state_op.describe()):
                op = migrations.SeparateDatabaseAndState(state_operations=[state_op])
                verdict = classify(op)
                self.assertEqual(verdict, 'forbidden')
                approvals = {'cmtest.0002_x': cm.Approval('destructive-ok', 'да')}
                for server in (False, True):
                    findings = cm.evaluate(
                        [('cmtest.0002_x', 'SeparateDatabaseAndState', verdict)],
                        approvals, manual_changed=True, server=server)
                    self.assertEqual(len(findings), 1)

    def test_separate_db_remove_field_destructive(self):
        op = migrations.SeparateDatabaseAndState(
            database_operations=[migrations.RemoveField('thing', 'note')],
            state_operations=[migrations.RemoveField('thing', 'note')],
        )
        self.assertEqual(classify(op), 'destructive')
        nested = migrations.SeparateDatabaseAndState(database_operations=[
            migrations.SeparateDatabaseAndState(database_operations=[
                migrations.RunSQL('SELECT 1'),
                migrations.RenameField('thing', 'name', 'title'),
            ]),
        ])
        self.assertEqual(classify(nested), 'destructive')
        # Промежуточные состояния: вторая операция видит поле после первой.
        chained = migrations.SeparateDatabaseAndState(database_operations=[
            migrations.AlterField('thing', 'name',
                                  models.CharField(max_length=10, null=True)),
            migrations.AlterField('thing', 'name', models.CharField(max_length=10)),
        ])
        self.assertEqual(classify(chained), 'destructive')

    # evaluate

    def test_destructive_ok_requires_manual_change(self):
        verdicts = [('cmtest.0002_x', 'RemoveField', 'destructive')]
        approvals = {'cmtest.0002_x': cm.Approval('destructive-ok', 'ручной релиз')}
        findings = cm.evaluate(verdicts, approvals, manual_changed=False, server=False)
        self.assertEqual(len(findings), 1)
        self.assertIn('deploy/manual/', findings[0].message)
        self.assertEqual(
            cm.evaluate(verdicts, approvals, manual_changed=True, server=False), [])
        # Сервер файл в deploy/manual/ не требует (это задерживает выкат отдельно).
        self.assertEqual(
            cm.evaluate(verdicts, approvals, manual_changed=False, server=True), [])
        unmarked = cm.evaluate(verdicts, {}, manual_changed=True, server=True)
        self.assertEqual(unmarked[0].migration, 'cmtest.0002_x')
        self.assertEqual(unmarked[0].kind, 'destructive')

    def test_expanding_and_unchecked_pass(self):
        self.assertEqual(cm.evaluate(
            [('a.0002_x', 'op', 'expanding'), ('a.0002_x', 'op', 'unchecked')], {},
            manual_changed=False, server=False), [])

    # --migrate-to-base: цели

    def test_base_targets_rules(self):
        graph = MigrationGraph()
        for node in (('auth', '0001'), ('auth', '0002'), ('local_a', '0001'),
                     ('local_a', '0002'), ('local_b', '0001')):
            graph.add_node(node, None)
        graph.add_dependency(None, ('auth', '0002'), ('auth', '0001'))
        graph.add_dependency(None, ('local_a', '0002'), ('local_a', '0001'))
        graph.add_dependency(None, ('local_a', '0001'), ('auth', '0001'))
        targets = cm.base_targets(graph, {'local_a', 'local_b'},
                                  {('local_a', '0001')})
        self.assertEqual(targets, [('auth', '0002'), ('local_a', '0001'),
                                   ('local_b', None)])
        # Узел из base, которого нет в графе (удалён/заменён), не цель;
        # последняя миграция из base — лист среди узлов base.
        targets = cm.base_targets(
            graph, {'local_a', 'local_b'},
            {('local_a', '0001'), ('local_a', '0002'), ('local_a', '0009_gone'),
             ('local_b', '0001')})
        self.assertEqual(targets, [('auth', '0002'), ('local_a', '0002'),
                                   ('local_b', '0001')])

    def test_local_app_labels_real_project(self):
        labels = cm.local_app_labels(cm.REPO_ROOT)
        for label in ('myprofile', 'register', 'mainview', 'payments'):
            self.assertIn(label, labels)
        # Пакеты из venv (он может лежать внутри репозитория) — не локальные.
        for label in ('admin', 'auth', 'contenttypes', 'rosetta', 'django_q',
                      'pywebpush', 'django_extensions'):
            self.assertNotIn(label, labels)
        self.assertEqual(labels, sorted(labels))

    # Реальный набор миграций проекта (Этап 0, Задача 15)

    @override_settings(MIGRATION_MODULES={})  # settings_test прячет миграции
    def test_real_set_server_no_errors(self):
        with self.subTest(base='HEAD', head='HEAD'):
            self.run_server_real_set('HEAD')
        root = _root_commit()
        if root is None:
            self.skipTest(SHALLOW_SKIP)
        with self.subTest(base=root, head='HEAD'):
            err = self.run_server_real_set(root)
            # Корневой коммит — без миграций в git: бутстрап.
            self.assertIn('bootstrap:', err)

    def run_server_real_set(self, base):
        """--server --base BASE --head HEAD → 0, загружен весь набор; вернуть stderr."""
        from django.db.migrations.loader import MigrationLoader

        loaders = []

        def real_loader(*args, **kwargs):
            loader = MigrationLoader(*args, **kwargs)
            loaders.append(loader)
            return loader

        err = io.StringIO()
        with mock.patch('django.db.migrations.loader.MigrationLoader',
                        side_effect=real_loader), \
                contextlib.redirect_stderr(err), \
                contextlib.redirect_stdout(io.StringIO()):
            code = cm.main(['--server', '--base', base, '--head', 'HEAD'])
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(len(loaders), 1, 'загрузчик не построен')
        self.assert_real_set_loaded(loaders[0])
        return err.getvalue()

    def assert_real_set_loaded(self, loader):
        """В графе — ровно все файлы миграций локальных приложений с диска."""
        nodes = set(loader.graph.nodes)
        self.assertGreater(len(nodes), 0)
        self.assertIn(('myprofile', '0001_initial'), nodes)
        for label in cm.local_app_labels(cm.REPO_ROOT):
            migrations_dir = Path(apps.get_app_config(label).path, 'migrations')
            on_disk = {(label, path.stem)
                       for path in migrations_dir.glob('[0-9]*.py')}
            with self.subTest(app=label):
                self.assertEqual({node for node in nodes if node[0] == label},
                                 on_disk)
        self.assertEqual(loader.detect_conflicts(), {})


SHALLOW_SKIP = ('неглубокий клон (shallow): корневой коммит недоступен — '
                'rev-list --max-parents=0 вернул бы границу клона, а не корень; '
                'нужен checkout с fetch-depth: 0')


def _git_out(*args):
    return subprocess.run(['git', '-C', str(cm.REPO_ROOT), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def _root_commit():
    """Корневой коммит HEAD (самый старый, если корней несколько).

    None в неглубоком клоне: там rev-list --max-parents=0 даёт границу клона
    (с миграциями в git это уже не бутстрап).
    """
    if _git_out('rev-parse', '--is-shallow-repository') == 'true':
        return None
    return _git_out('rev-list', '--max-parents=0', 'HEAD').split()[-1]


class CoreRepoTests(CmtestRepoMixin, SimpleTestCase):
    """CLI на временном git-репозитории (без БД)."""

    def test_modified_existing_migration_is_error(self):
        base = self.repo.commit('base')
        self.repo.write('cmtest/migrations/0001_initial.py',
                        INITIAL.replace('max_length=10', 'max_length=12'))
        head = self.repo.commit('head')
        self.repo.checkout(head)
        for mode in ([], ['--server']):
            with self.subTest(mode=mode):
                code, err = self.run_main(*mode, '--base', base, '--head', head)
                self.assertEqual(code, 1, err)
                self.assertIn('cmtest.0001_initial', err)

    def test_deleted_existing_migration_is_error(self):
        base = self.repo.commit('base')
        self.repo.remove('cmtest/migrations/0001_initial.py')
        head = self.repo.commit('head')
        self.repo.checkout(head)
        for mode in ([], ['--server']):
            with self.subTest(mode=mode):
                code, err = self.run_main(*mode, '--base', base, '--head', head)
                self.assertEqual(code, 1, err)
                self.assertIn('cmtest.0001_initial', err)

    def test_migration_file_changes_lists(self):
        base = self.repo.commit('base')
        self.repo.write('cmtest/migrations/0002_remove_note.py', REMOVE_NOTE)
        self.repo.write('cmtest/migrations/__init__.py', '# changed\n')
        self.repo.write('deploy/manual/TEMPLATE.txt', 'шаблон\n')
        head = self.repo.commit('head')
        added, changed = cm.migration_file_changes(self.repo.path, base, head)
        self.assertEqual(added, ['cmtest/migrations/0002_remove_note.py'])
        self.assertEqual(changed, [])
        self.assertFalse(cm.manual_changed(self.repo.path, base, head))
        self.repo.write('deploy/manual/0002-drop-note.txt', 'шаги\n')
        head2 = self.repo.commit('manual')
        self.assertTrue(cm.manual_changed(self.repo.path, base, head2))
        self.assertTrue(cm.manual_changed(self.repo.path, head, head2))
        self.assertFalse(cm.is_bootstrap(self.repo.path, base))

    def test_approvals_changed_line_via_cli_is_error(self):
        self.repo.append('deploy/migration_approvals.txt',
                         'cmtest.0001_initial reviewed было\n')
        base = self.repo.commit('base')
        self.repo.write('deploy/migration_approvals.txt',
                        APPROVALS_HEADER + 'cmtest.0001_initial reviewed стало\n')
        head = self.repo.commit('head')
        self.repo.checkout(head)
        for mode in ([], ['--server']):
            with self.subTest(mode=mode):
                code, err = self.run_main(*mode, '--base', base, '--head', head)
                self.assertEqual(code, 1, err)
                self.assertIn('migration_approvals.txt', err)

    def test_approvals_append_for_merged_migration_passes(self):
        # 0002 уже влита (в base) без отметки; новый PR только дописывает строку.
        self.repo.write('cmtest/migrations/0002_remove_note.py', REMOVE_NOTE)
        base = self.repo.commit('base')
        self.repo.append('deploy/migration_approvals.txt',
                         'cmtest.0002_remove_note destructive-ok колонка не читается\n')
        head = self.repo.commit('head')
        self.repo.checkout(head)
        for mode in ([], ['--server']):
            with self.subTest(mode=mode):
                code, err = self.run_main(*mode, '--base', base, '--head', head)
                self.assertEqual(code, 0, err)

    def test_server_mode_unmarked_destructive_error(self):
        base, head = self.base_and_head_with_remove()
        code, err = self.run_main('--server', '--base', base, '--head', head)
        self.assertEqual(code, 1, err)
        self.assertIn('cmtest.0002_remove_note', err)

    def test_server_mode_reviewed_is_not_enough(self):
        base, head = self.base_and_head_with_remove(
            'cmtest.0002_remove_note reviewed посмотрели\n')
        code, err = self.run_main('--server', '--base', base, '--head', head)
        self.assertEqual(code, 1, err)
        self.assertIn('destructive-ok', err)

    def test_server_mode_after_approval_line_passes(self):
        base, head = self.base_and_head_with_remove(
            'cmtest.0002_remove_note destructive-ok колонка не читается с N\n')
        code, err = self.run_main('--server', '--base', base, '--head', head)
        self.assertEqual(code, 0, err)

    def test_server_mode_no_db_connection(self):
        base, head = self.base_and_head_with_remove()
        with mock.patch(
            'django.db.backends.base.base.BaseDatabaseWrapper.ensure_connection',
            side_effect=AssertionError('DB touched'),
        ):
            code, err = self.run_main('--server', '--base', base, '--head', head)
        self.assertEqual(code, 1, err)
        self.assertNotIn('DB touched', err)

    def test_server_mode_builds_loader_without_added_migrations(self):
        base = self.repo.commit('base')
        head = self.repo.commit('head')
        self.repo.write('cmtest/migrations/0002_broken.py',
                        'from django.db import migrations\n'
                        'class Migration(migrations.Migration):\n'
                        "    dependencies = [('cmtest', '0099_missing')]\n")
        # Файл в рабочем дереве (не в коммитах): загрузчик всё равно его разбирает.
        code, err = self.run_main('--server', '--base', base, '--head', head)
        self.assertEqual(code, 2, err)
        code, err = self.run_main('--base', base, '--head', head)
        self.assertEqual(code, 0, err)

    def test_server_mode_unmarked_runpython_passes(self):
        # Класс review сервер не перепроверяет (это делает CI): без отметки — 0.
        base = self.repo.commit('base')
        self.repo.write('cmtest/migrations/0002_data.py', RUNPYTHON_DATA)
        head = self.repo.commit('head')
        self.repo.checkout(head)
        code, err = self.run_main('--server', '--base', base, '--head', head)
        self.assertEqual(code, 0, err)

    def test_non_digit_migration_unmarked_remove_is_error(self):
        # Django загружает любой модуль migrations/ не на «_»/«~».
        base = self.repo.commit('base')
        self.repo.write('cmtest/migrations/remove_note.py', REMOVE_NOTE)
        head = self.repo.commit('head')
        self.repo.checkout(head)
        added, _changed = cm.migration_file_changes(self.repo.path, base, head)
        self.assertEqual(added, ['cmtest/migrations/remove_note.py'])
        code, err = self.run_main('--server', '--base', base, '--head', head)
        self.assertEqual(code, 1, err)
        self.assertIn('cmtest.remove_note', err)

    def test_non_digit_migration_modified_is_error(self):
        self.repo.write('cmtest/migrations/remove_note.py', REMOVE_NOTE)
        base = self.repo.commit('base')
        self.repo.write('cmtest/migrations/remove_note.py',
                        REMOVE_NOTE.replace("name='note'", "name='name'"))
        head = self.repo.commit('head')
        self.repo.checkout(head)
        for mode in ([], ['--server']):
            with self.subTest(mode=mode):
                code, err = self.run_main(*mode, '--base', base, '--head', head)
                self.assertEqual(code, 1, err)
                self.assertIn('cmtest.remove_note', err)

    def test_added_migration_replaced_by_squash_is_not_dropped(self):
        base = self.repo.commit('base')
        self.repo.write('cmtest/migrations/0002_remove_note.py', REMOVE_NOTE)
        self.repo.write('cmtest/migrations/0003_squashed.py', SQUASHED)
        head = self.repo.commit('head')
        self.repo.checkout(head)
        code, err = self.run_main('--server', '--base', base, '--head', head)
        self.assertEqual(code, 2, err)
        self.assertIn('cmtest.0002_remove_note', err)
        self.assertIn('squash', err)

    def test_manual_changed_sees_renamed_file(self):
        self.repo.git('config', 'diff.renames', 'true')
        self.repo.write('deploy/manual/0002-a.txt', 'шаги\n')
        base = self.repo.commit('base')
        self.repo.git('mv', 'deploy/manual/0002-a.txt', 'deploy/manual/0002-b.txt')
        head = self.repo.commit('rename')
        self.assertTrue(cm.manual_changed(self.repo.path, base, head))

    def test_invalid_approval_line_in_base_does_not_block(self):
        self.repo.append('deploy/migration_approvals.txt',
                         'cmtest.0001_initial approved неизвестный вид\n')
        base = self.repo.commit('base')
        self.repo.append('deploy/migration_approvals.txt',
                         'cmtest.0001_initial reviewed верная новая строка\n')
        head = self.repo.commit('head')
        self.repo.checkout(head)
        for mode in ([], ['--server']):
            with self.subTest(mode=mode):
                code, err = self.run_main(*mode, '--base', base, '--head', head)
                self.assertEqual(code, 0, err)
        # Неверная строка, дописанная в диапазоне, — ошибка.
        self.repo.append('deploy/migration_approvals.txt', 'cmtest.0001_initial\n')
        head2 = self.repo.commit('head2')
        self.repo.checkout(head2)
        for mode in ([], ['--server']):
            with self.subTest(mode=mode, head='head2'):
                code, err = self.run_main(*mode, '--base', base, '--head', head2)
                self.assertEqual(code, 1, err)
                self.assertIn('строка', err)

    def test_app_label_for_path(self):
        self.assertEqual(
            cm.app_label_for('cmtest/migrations/0002_x.py', self.repo.path), 'cmtest')
        self.assertIsNone(
            cm.app_label_for('ghost/migrations/0001_initial.py', self.repo.path))
        # Метка ищется по пути: одноимённый каталог в другом корне — не то приложение.
        other = tempfile.mkdtemp(prefix='cmtest-other-')
        try:
            self.assertIsNone(cm.app_label_for('cmtest/migrations/0002_x.py', other))
        finally:
            _rmtree(other)
        base = self.repo.commit('base')
        self.repo.write('ghost/__init__.py', '')
        self.repo.write('ghost/migrations/__init__.py', '')
        self.repo.write('ghost/migrations/0001_initial.py', REMOVE_NOTE)
        head = self.repo.commit('head')
        self.repo.checkout(head)
        for mode in ([], ['--server']):
            with self.subTest(mode=mode):
                code, err = self.run_main(*mode, '--base', base, '--head', head)
                self.assertEqual(code, 2, err)
                self.assertIn('ghost/migrations/0001_initial.py', err)

    def test_bad_sha_is_usage_error(self):
        base = self.repo.commit('base')
        code, err = self.run_main('--server', '--base', base, '--head', 'f' * 40)
        self.assertEqual(code, 2, err)
        code, _err = self.run_main('--server', '--base', base)
        self.assertEqual(code, 2)

    def test_ci_mode_without_added_migrations_does_not_touch_db(self):
        self.repo.write('cmtest/migrations/0002_remove_note.py', REMOVE_NOTE)
        base = self.repo.commit('base')
        self.repo.append('deploy/migration_approvals.txt',
                         'cmtest.0002_remove_note destructive-ok колонка не читается\n')
        head = self.repo.commit('head')
        self.repo.checkout(head)
        with mock.patch(
            'django.db.backends.base.base.BaseDatabaseWrapper.ensure_connection',
            side_effect=AssertionError('DB touched'),
        ):
            code, err = self.run_main('--base', base, '--head', head)
        self.assertEqual(code, 0, err)

    def test_list_local_apps(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cm.main(['--list-local-apps', '--repo', self.repo.path])
        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue().splitlines(), ['cmtest'])

    def test_check_packages(self):
        code, err = self.run_main('--check-packages')
        self.assertEqual(code, 0, err)
        self.repo.remove('cmtest/migrations/__init__.py')
        code, err = self.run_main('--check-packages')
        self.assertEqual(code, 1, err)
        self.assertIn('cmtest', err)
        self.assertIn('migrations/__init__.py', err)

    def test_migrate_to_base_requires_base(self):
        code, err = self.run_main('--migrate-to-base')
        self.assertEqual(code, 2, err)
        code, err = self.run_main('--migrate-to-base', '--server', '--base', 'HEAD')
        self.assertEqual(code, 2, err)


class BootstrapRepoTests(CmtestRepoMixin, SimpleTestCase):
    bootstrap = True

    def test_bootstrap_base_without_migrations(self):
        base, head = self.base_and_head_with_remove()
        self.assertTrue(cm.is_bootstrap(self.repo.path, base))
        for mode in ([], ['--server']):
            with self.subTest(mode=mode):
                code, err = self.run_main(*mode, '--base', base, '--head', head)
                self.assertEqual(code, 0, err)
                self.assertIn('bootstrap:', err)


# ── PostgreSQL: классификация с SQL и CI-режим ───────────────────────────────

ON_POSTGRES = connection.vendor == 'postgresql'


def _drop_cmtest_objects():
    """Удалить таблицы cmtest_* и записи cmtest в django_migrations."""
    with connection.cursor() as cursor:
        for name in connection.introspection.table_names(cursor):
            if name.startswith('cmtest_'):
                cursor.execute(
                    f'DROP TABLE IF EXISTS {connection.ops.quote_name(name)} CASCADE')
    recorder = MigrationRecorder(connection)
    if recorder.has_table():
        recorder.migration_qs.filter(app='cmtest').delete()


def _column_nullable(table, column):
    with connection.cursor() as cursor:
        for info in connection.introspection.get_table_description(cursor, table):
            if info.name == column:
                return info.null_ok
    raise AssertionError(f'нет колонки {table}.{column}')


@skipUnless(ON_POSTGRES, 'нужен PostgreSQL (CI: deploy-test; локально — Docker)')
class PostgresTests(TransactionTestCase):

    def setUp(self):
        super().setUp()
        self.state = self.create_table(thing_state())

    def tearDown(self):
        _drop_cmtest_objects()
        super().tearDown()

    def create_table(self, state):
        _drop_cmtest_objects()
        with connection.schema_editor() as editor:
            editor.create_model(state.apps.get_model('cmtest', 'Thing'))
        return state

    def classify(self, op, state=None, **kwargs):
        return classify(op, state if state is not None else self.state,
                        connection=connection, **kwargs)

    def sql(self, op, state=None):
        from_state = state if state is not None else self.state
        to_state = from_state.clone()
        op.state_forwards('cmtest', to_state)
        return cm.collect_sql(op, 'cmtest', from_state, to_state, connection)

    def test_alterfield_choices_only_expanding(self):
        op = migrations.AlterField('thing', 'name', models.CharField(
            max_length=10, choices=[('a', 'A'), ('b', 'B')]))
        self.assertEqual(self.sql(op), [])
        self.assertEqual(self.classify(op), 'expanding')

    def test_alterfield_verbose_name_only_expanding(self):
        op = migrations.AlterField('thing', 'name', models.CharField(
            max_length=10, verbose_name='имя', help_text='подсказка'))
        self.assertEqual(self.sql(op), [])
        self.assertEqual(self.classify(op), 'expanding')

    def test_alterfield_max_length_needs_review(self):
        op = migrations.AlterField('thing', 'name', models.CharField(max_length=20))
        self.assertTrue(self.sql(op))
        self.assertEqual(self.classify(op), 'review')

    def test_drop_unique_needs_review(self):
        state = self.create_table(thing_state(
            [('code', models.CharField(max_length=5, null=True, unique=True))]))
        op = migrations.AlterField('thing', 'code',
                                   models.CharField(max_length=5, null=True))
        # Имя ограничения редактор берёт из БД (она в состоянии базы).
        sql = ' '.join(self.sql(op, state))
        self.assertIn('DROP CONSTRAINT', sql.upper())
        verdict = self.classify(op, state)
        self.assertEqual(verdict, 'review')
        self.assertEqual(len(cm.evaluate([('cmtest.0002_x', 'AlterField', verdict)],
                                         {}, manual_changed=False, server=False)), 1)
        self.assertEqual(cm.evaluate(
            [('cmtest.0002_x', 'AlterField', verdict)],
            {'cmtest.0002_x': cm.Approval('reviewed', 'маленькая таблица')},
            manual_changed=False, server=False), [])

    def test_two_migrations_same_field_second_sees_first(self):
        m2 = make_migration('0002_nullable', [migrations.AlterField(
            'thing', 'name', models.CharField(max_length=10, null=True))])
        m3 = make_migration('0003_not_null', [migrations.AlterField(
            'thing', 'name', models.CharField(max_length=10))])
        seen = []
        real = cm.classify_migration

        def spy(migration, state, new_models, *, connection=None):
            seen.append((migration.name, _column_nullable('cmtest_thing', 'name')))
            return real(migration, state, new_models, connection=connection)

        with mock.patch.object(cm, 'classify_migration', spy):
            verdicts = cm.check_sequence([m2, m3], self.state, connection, set())
        self.assertEqual([v[2] for v in verdicts], ['expanding', 'destructive'])
        # 0003 классифицирована, когда 0002 уже применена в БД.
        self.assertEqual(seen, [('0002_nullable', False), ('0003_not_null', True)])
        self.assertFalse(_column_nullable('cmtest_thing', 'name'))
        applied = MigrationRecorder(connection).applied_migrations()
        self.assertIn(('cmtest', '0002_nullable'), applied)
        self.assertIn(('cmtest', '0003_not_null'), applied)

    def test_whitelist_each(self):
        ops = {
            'CreateModel': migrations.CreateModel('Other', [
                ('id', models.AutoField(primary_key=True)),
                ('title', models.CharField(max_length=20)),
            ]),
            'AddField nullable': migrations.AddField(
                'thing', 'extra', models.CharField(max_length=20, null=True)),
            'AddField M2M': migrations.AddField(
                'thing', 'tags', models.ManyToManyField('cmtest.Thing')),
            'AlterModelOptions': migrations.AlterModelOptions(
                'thing', {'ordering': ['name'], 'verbose_name': 'вещь'}),
            'AlterModelManagers': migrations.AlterModelManagers(
                'thing', [('things', models.Manager())]),
            'AlterField NOT NULL -> NULL': migrations.AlterField(
                'thing', 'name',
                models.CharField(max_length=10, null=True, verbose_name='имя')),
        }
        with_sql = {'CreateModel', 'AddField nullable', 'AddField M2M',
                    'AlterField NOT NULL -> NULL'}
        for label, op in ops.items():
            with self.subTest(op=label):
                if label in with_sql:
                    # Белый список, а не пустой SQL.
                    self.assertTrue(self.sql(op))
                self.assertEqual(self.classify(op), 'expanding')

    def test_alterfield_null_relax_with_type_change_needs_review(self):
        op = migrations.AlterField('thing', 'name',
                                   models.CharField(max_length=20, null=True))
        self.assertEqual(self.classify(op), 'review')

    def test_outside_whitelist_needs_review(self):
        indexed = thing_state(options={
            'indexes': [models.Index(fields=['name'], name='cmtest_name_idx')],
            'constraints': [models.UniqueConstraint(fields=['note'],
                                                    name='cmtest_note_uniq')],
        })
        ops = {
            'AddIndex': (migrations.AddIndex(
                'thing', models.Index(fields=['name'], name='cmtest_name_idx')), None),
            'AddConstraint': (migrations.AddConstraint(
                'thing', models.UniqueConstraint(fields=['name'],
                                                 name='cmtest_name_uniq')), None),
            'AlterUniqueTogether': (migrations.AlterUniqueTogether(
                'thing', {('name', 'note')}), None),
            'RemoveIndex': (migrations.RemoveIndex('thing', 'cmtest_name_idx'), indexed),
            'RemoveConstraint': (migrations.RemoveConstraint(
                'thing', 'cmtest_note_uniq'), indexed),
            'RenameIndex': (migrations.RenameIndex(
                'thing', new_name='cmtest_name_idx2', old_name='cmtest_name_idx'),
                indexed),
            'AddField unique': (migrations.AddField(
                'thing', 'code', models.CharField(max_length=5, null=True,
                                                  unique=True)), None),
            'AddField db_index': (migrations.AddField(
                'thing', 'code', models.CharField(max_length=5, null=True,
                                                  db_index=True)), None),
            'AddField nullable FK': (migrations.AddField(
                'thing', 'parent', models.ForeignKey(
                    'cmtest.Thing', null=True, on_delete=models.CASCADE)), None),
        }
        approvals = {'cmtest.0002_x': cm.Approval('reviewed', 'посмотрели')}
        for label, (op, state) in ops.items():
            with self.subTest(op=label):
                verdict = self.classify(op, state)
                self.assertEqual(verdict, 'review')
                verdicts = [('cmtest.0002_x', label, verdict)]
                self.assertEqual(len(cm.evaluate(verdicts, {}, manual_changed=False,
                                                 server=False)), 1)
                self.assertEqual(cm.evaluate(verdicts, approvals,
                                             manual_changed=False, server=False), [])

    def test_addfield_db_default_expanding(self):
        op = migrations.AddField('thing', 'active', models.BooleanField(
            default=False, db_default=False))
        self.assertTrue(self.sql(op))
        self.assertEqual(self.classify(op), 'expanding')

    def test_addfield_boolean_default_without_db_default_destructive(self):
        op = migrations.AddField('thing', 'active', models.BooleanField(default=False))
        self.assertEqual(self.classify(op), 'destructive')

    def test_sql_generation_error_is_review(self):
        op = migrations.AlterField('thing', 'name', models.CharField(
            max_length=10, verbose_name='имя'))
        self.assertEqual(self.classify(op), 'expanding')
        with mock.patch.object(op, 'database_forwards', side_effect=ValueError('x')):
            self.assertEqual(self.classify(op), 'review')

    def test_runpython_not_called_by_classification(self):
        calls = []

        def forwards(apps_, schema_editor):
            calls.append('forwards')

        op = migrations.RunPython(forwards, migrations.RunPython.noop)
        self.assertEqual(self.classify(op), 'review')
        sql_op = migrations.RunSQL('UPDATE cmtest_thing SET note = NULL')
        with mock.patch.object(sql_op, 'database_forwards',
                               side_effect=AssertionError('RunSQL executed')):
            self.assertEqual(self.classify(sql_op), 'review')
        self.assertEqual(calls, [])

    def test_migrate_to_base_real_project_base_equals_head(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(cm.main(['--migrate-to-base', '--base', 'HEAD']), 0,
                             err.getvalue())
            self.assertEqual(cm.main(['--base', 'HEAD', '--head', 'HEAD']), 0,
                             err.getvalue())

    def test_real_set_bootstrap_green(self):
        # CI-режим на реальном наборе: база — корневой коммит (миграций в git
        # нет — бутстрап), БД тестового раннера уже мигрирована по набору с диска.
        root = _root_commit()
        if root is None:
            self.skipTest(SHALLOW_SKIP)
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = cm.main(['--base', root, '--head', 'HEAD'])
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn('bootstrap:', err.getvalue())
        applied = MigrationRecorder(connection).applied_migrations()
        self.assertIn(('myprofile', '0001_initial'), applied)


ALTER_NAME_20 = '''\
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('cmtest', '0001_initial')]
    operations = [migrations.AlterField(
        model_name='thing', name='name', field=models.CharField(max_length=20))]
'''

NAME_CHOICES = '''\
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('cmtest', '0002_name_20')]
    operations = [migrations.AlterField(
        model_name='thing', name='name',
        field=models.CharField(max_length=20, choices=[('a', 'A')]))]
'''


@skipUnless(ON_POSTGRES, 'нужен PostgreSQL (CI: deploy-test; локально — Docker)')
class PostgresRepoTests(CmtestRepoMixin, TransactionTestCase):
    """CI-режим CLI на временном репозитории и настоящей БД."""

    def setUp(self):
        super().setUp()
        _drop_cmtest_objects()

    def tearDown(self):
        _drop_cmtest_objects()
        super().tearDown()

    def applied_cmtest(self):
        return sorted(name for app, name in
                      MigrationRecorder(connection).applied_migrations()
                      if app == 'cmtest')

    def test_ci_flow_review_then_reviewed(self):
        base = self.repo.commit('base')
        self.repo.write('cmtest/migrations/0002_name_20.py', ALTER_NAME_20)
        self.repo.write('cmtest/migrations/0003_choices.py', NAME_CHOICES)
        head = self.repo.commit('head')
        self.repo.append('deploy/migration_approvals.txt',
                         'cmtest.0002_name_20 reviewed маленькая таблица\n')
        head2 = self.repo.commit('approved')
        self.repo.checkout(head2)

        code, err = self.run_main('--migrate-to-base', '--base', base)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.applied_cmtest(), ['0001_initial'])

        code, err = self.run_main('--base', base, '--head', head)
        self.assertEqual(code, 1, err)
        self.assertIn('cmtest.0002_name_20', err)
        self.assertIn('reviewed', err)
        self.assertNotIn('cmtest.0003_choices', err)
        # Проверка применила проверяемые миграции по одной.
        self.assertEqual(self.applied_cmtest(),
                         ['0001_initial', '0002_name_20', '0003_choices'])

        # Повторно к базе: лишнее откатывается.
        code, err = self.run_main('--migrate-to-base', '--base', base)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.applied_cmtest(), ['0001_initial'])

        code, err = self.run_main('--base', base, '--head', head2)
        self.assertEqual(code, 0, err)

    def test_ci_db_not_at_base_is_error(self):
        base = self.repo.commit('base')
        self.repo.write('cmtest/migrations/0002_name_20.py', ALTER_NAME_20)
        head = self.repo.commit('head')
        self.repo.checkout(head)
        # БД пуста: в плане локальных есть 0001_initial, не только добавленные.
        code, err = self.run_main('--base', base, '--head', head)
        self.assertEqual(code, 2, err)
        self.assertIn('не в состоянии базы', err)
        self.assertIn('cmtest.0001_initial', err)

    def test_migrate_to_base_new_local_app_is_zero(self):
        # В base у cmtest нет миграций: приложение новое → zero.
        self.repo.remove('cmtest/migrations/0001_initial.py')
        base = self.repo.commit('base')
        self.repo.write('cmtest/migrations/0001_initial.py', INITIAL)
        head = self.repo.commit('head')
        self.repo.checkout(head)
        code, err = self.run_main('--migrate-to-base', '--base', head)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.applied_cmtest(), ['0001_initial'])
        code, err = self.run_main('--migrate-to-base', '--base', base)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.applied_cmtest(), [])
        code, err = self.run_main('--base', base, '--head', head)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.applied_cmtest(), ['0001_initial'])
