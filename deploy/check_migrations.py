"""Проверка миграций диапазона base..head (CI и сервер выката).

Правила — спека docs/superpowers/specs/2026-12-14-ci-cd-design.md,
блок «deploy/check_migrations.py»:

* существующие файлы миграций (есть в base) нельзя менять и удалять;
* deploy/migration_approvals.txt только дописывается; отметка берётся из head;
* добавленные миграции классифицируются по операциям:
  forbidden > destructive > review > expanding/unchecked.

Режимы:

* ``--server`` — без БД: загрузчик миграций без соединения, только класс
  «разрушающие» (по типу операции и состоянию моделей) и его отметки;
* CI (без ``--server``) — полная классификация с SQL на PostgreSQL: БД
  должна быть в состоянии базы (``--migrate-to-base``), проверяемые миграции
  применяются по одной; если добавленных миграций нет — к БД не обращается;
* ``--migrate-to-base --base SHA`` — привести БД к состоянию базы;
* ``--list-local-apps`` — метки локальных приложений, по строке;
* ``--check-packages`` — у локальных приложений с моделями есть
  ``migrations/__init__.py``.

Выход: 0 — чисто; 1 — нарушения (по строке в stderr:
``<app.migration>: <операция>: <причина>``); 2 — ошибка использования/внутренняя.

Django настраивается только в блоке ``__main__``; ``main()`` рассчитывает на
уже настроенный Django (в тестах — settings_test).
"""

import argparse
import functools
import os
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import NamedTuple

from django.apps import apps
from django.db.migrations.operations import (
    AddField,
    AlterField,
    AlterModelManagers,
    AlterModelOptions,
    AlterModelTable,
    CreateModel,
    DeleteModel,
    RemoveField,
    RenameField,
    RenameModel,
    RunPython,
    RunSQL,
    SeparateDatabaseAndState,
)
from django.db.models.fields import NOT_PROVIDED, AutoFieldMixin

REPO_ROOT = Path(__file__).resolve().parent.parent

APPROVALS_PATH = 'deploy/migration_approvals.txt'
MANUAL_DIR = 'deploy/manual/'
MANUAL_TEMPLATE = 'deploy/manual/TEMPLATE.txt'
BOOTSTRAP_MARKER = 'myprofile/migrations/0001_initial.py'
# Django (MigrationLoader.load_disk) загружает любой модуль migrations/, имя
# которого не начинается с «_» или «~» — не только 0001_….
MIGRATIONS_PATHSPEC = '*/migrations/*.py'

APPROVAL_KINDS = ('reviewed', 'destructive-ok')
SEVERITY = {'expanding': 0, 'unchecked': 0, 'review': 1, 'destructive': 2,
            'forbidden': 3}

_MIGRATION_FILE_RE = re.compile(r'^(?P<pkg>.+)/migrations/(?P<name>[^_~/][^/]*)\.py$')
_APPROVAL_KEY_RE = re.compile(r'^[A-Za-z_]\w*\.\w+$')
_DESTRUCTIVE_SQL_RE = re.compile(r'(?i)\b(DROP|RENAME|TRUNCATE)\b')
_DOLLAR_TAG_RE = re.compile(r'\$(?:[A-Za-z_][A-Za-z_0-9]*)?\$')


class CheckError(Exception):
    """Ошибка использования или окружения — выход 2."""


class Approval(NamedTuple):
    kind: str
    reason: str


class Finding(NamedTuple):
    migration: str
    operation: str
    kind: str
    message: str


# ── отметки ──────────────────────────────────────────────────────────────────

def _significant_lines(text):
    """(номер, строка) без пустых строк и комментариев ``#``."""
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if line and not line.startswith('#'):
            yield lineno, line


def parse_approvals(text, *, known_lines=frozenset()):
    """Разобрать deploy/migration_approvals.txt.

    Строка: ``<app>.<migration> reviewed|destructive-ok <причина>``.
    Возвращает (отметки по ключу 'app.migration', ошибки). Более поздняя
    строка для той же миграции заменяет раннюю (файл только дописывается —
    так reviewed «повышается» до destructive-ok).

    ``known_lines`` — номера строк, уже бывших в базе (префикс): их ошибки
    формата не сообщаются — исправить их нельзя (файл только дописывается),
    а неверная строка отметкой не считается.
    """
    approvals = {}
    errors = []
    for lineno, line in _significant_lines(text or ''):
        parts = line.split(None, 2)
        if len(parts) < 2 or not _APPROVAL_KEY_RE.match(parts[0]):
            errors.append((lineno, f'строка {lineno}: неверный формат, ожидается '
                                   f'«<app>.<migration> reviewed|destructive-ok <причина>»'))
            continue
        key, kind = parts[0], parts[1]
        if kind not in APPROVAL_KINDS:
            errors.append((lineno, f'строка {lineno}: неизвестный вид отметки '
                                   f'«{kind}» (допустимы: {", ".join(APPROVAL_KINDS)})'))
            continue
        reason = parts[2].strip() if len(parts) > 2 else ''
        if not reason:
            errors.append((lineno, f'строка {lineno}: у отметки {key} нет причины'))
            continue
        approvals[key] = Approval(kind, reason)
    errors = [message for lineno, message in errors if lineno not in known_lines]
    return approvals, errors


def base_prefix_lines(base_text, head_text):
    """Номера строк головы, входящих в общий с базой префикс значимых строк."""
    if base_text is None:
        return frozenset()
    base_lines = [line for _n, line in _significant_lines(base_text)]
    known = set()
    for index, (lineno, line) in enumerate(_significant_lines(head_text or '')):
        if index >= len(base_lines) or base_lines[index] != line:
            break
        known.add(lineno)
    return frozenset(known)


def approvals_append_only(base_text, head_text):
    """Значимые строки базы должны быть префиксом значимых строк головы."""
    if base_text is None:
        return []
    base_lines = [line for _n, line in _significant_lines(base_text)]
    head_lines = [line for _n, line in _significant_lines(head_text or '')]
    for index, line in enumerate(base_lines):
        if index >= len(head_lines) or head_lines[index] != line:
            return [f'строка отметки «{line}» изменена, удалена или перед ней '
                    f'вставлена новая — файл можно только дописывать']
    return []


# ── git ──────────────────────────────────────────────────────────────────────

def _git(repo, *args, check=True):
    result = subprocess.run(
        ['git', '-c', 'core.quotepath=false', '-C', str(repo), *args],
        capture_output=True, text=True, encoding='utf-8',
        errors='surrogateescape',
    )
    if check and result.returncode != 0:
        raise CheckError(f'git {" ".join(args)}: {result.stderr.strip()}')
    return result


def _split_z(output):
    return [item for item in output.split('\0') if item]


def _is_migration_file(path):
    return _MIGRATION_FILE_RE.match(path) is not None


def resolve_commit(repo, rev):
    """Полный SHA коммита или CheckError."""
    result = _git(repo, 'rev-parse', '--verify', '--quiet', '--end-of-options',
                  f'{rev}^{{commit}}', check=False)
    sha = result.stdout.strip()
    if result.returncode != 0 or not sha:
        raise CheckError(f'нет такого коммита: {rev}')
    return sha


def git_file_text(repo, sha, path):
    """Содержимое файла в коммите или None, если файла нет."""
    if _git(repo, 'cat-file', '-e', f'{sha}:{path}', check=False).returncode != 0:
        return None
    return _git(repo, 'cat-file', 'blob', f'{sha}:{path}').stdout


def migration_file_changes(repo, base, head):
    """(добавленные, изменённые_или_удалённые) файлы миграций base..head."""
    out = _git(repo, 'diff', '--name-status', '--no-renames', '-z', base, head,
               '--', MIGRATIONS_PATHSPEC).stdout
    items = _split_z(out)
    added, changed = [], []
    for status, path in zip(items[0::2], items[1::2]):
        if not _is_migration_file(path):
            continue
        (added if status == 'A' else changed).append(path)
    return added, changed


def manual_changed(repo, base, head):
    """Добавлен или изменён файл в deploy/manual/ (кроме TEMPLATE.txt)."""
    out = _git(repo, 'diff', '--name-only', '--no-renames', '--diff-filter=AM', '-z',
               base, head,
               '--', MANUAL_DIR).stdout
    return any(path != MANUAL_TEMPLATE for path in _split_z(out))


def is_bootstrap(repo, base):
    """В base миграции ещё не отслеживались (нет myprofile/.../0001_initial.py)."""
    return _git(repo, 'cat-file', '-e', f'{base}:{BOOTSTRAP_MARKER}',
                check=False).returncode != 0


def migration_files_at(repo, sha):
    """Все файлы миграций в коммите."""
    out = _git(repo, 'ls-tree', '-r', '--name-only', '-z', sha).stdout
    return [path for path in _split_z(out) if _is_migration_file(path)]


# ── приложения ───────────────────────────────────────────────────────────────

@functools.lru_cache(maxsize=8)
def _resolved_app_paths(configs):
    return {Path(path).resolve(): label for label, path in configs}


def app_label_for(path, repo):
    """Метка приложения для файла миграции по пути пакета (не по имени каталога)."""
    match = _MIGRATION_FILE_RE.match(path)
    if not match:
        return None
    pkg_dir = Path(repo).joinpath(*PurePosixPath(match['pkg']).parts).resolve()
    configs = tuple((cfg.label, cfg.path) for cfg in apps.get_app_configs())
    return _resolved_app_paths(configs).get(pkg_dir)


def _node_for(path, repo):
    label = app_label_for(path, repo)
    if label is None:
        return None
    return label, _MIGRATION_FILE_RE.match(path)['name']


def _display_name(path, repo):
    match = _MIGRATION_FILE_RE.match(path)
    if not match:
        return path
    label = app_label_for(path, repo) or match['pkg'].replace('/', '.')
    return f'{label}.{match["name"]}'


# ── классификация ────────────────────────────────────────────────────────────

def _quoted_end(sql, start, quote, backslash=False):
    """Индекс после закрывающей кавычки (удвоенная — экранирование) или -1."""
    j, n = start + 1, len(sql)
    while j < n:
        if backslash and sql[j] == '\\':
            j += 2
            continue
        if sql[j] == quote:
            if j + 1 < n and sql[j + 1] == quote:
                j += 2
                continue
            return j + 1
        j += 1
    return -1


def _after_word(sql, i):
    return i > 0 and (sql[i - 1].isalnum() or sql[i - 1] == '_')


def _strip_sql(sql):
    """SQL без комментариев (``--``, ``/* */``) и литералов (``'…'``, ``E'…'``,
    ``$tag$…$tag$``). Идентификаторы в двойных кавычках копируются как есть
    (внутри них ``'`` и ``--`` ничего не начинают; ``"drop"`` остаётся видимым).

    Незакрытый комментарий, литерал или идентификатор оставляет остаток как
    есть (такой SQL всё равно невалиден, а ложное срабатывание безопаснее
    пропуска).
    """
    out = []
    i, n = 0, len(sql)
    while i < n:
        if sql.startswith('--', i):
            end = sql.find('\n', i)
            i = n if end < 0 else end
            out.append(' ')
            continue
        if sql.startswith('/*', i):
            end = sql.find('*/', i + 2)
            if end < 0:
                out.append(sql[i:])
                break
            i = end + 2
            out.append(' ')
            continue
        char = sql[i]
        if char == '"':
            end = _quoted_end(sql, i, '"')
            if end < 0:
                out.append(sql[i:])
                break
            out.append(sql[i:end])
            i = end
            continue
        if (char in 'eE' and i + 1 < n and sql[i + 1] == "'"
                and not _after_word(sql, i)):
            end = _quoted_end(sql, i + 1, "'", backslash=True)
            if end < 0:
                out.append(sql[i:])
                break
            i = end
            out.append(' ')
            continue
        if char == "'":
            end = _quoted_end(sql, i, "'")
            if end < 0:
                out.append(sql[i:])
                break
            i = end
            out.append(' ')
            continue
        if char == '$' and not _after_word(sql, i):
            tag = _DOLLAR_TAG_RE.match(sql, i)
            if tag:
                end = sql.find(tag.group(0), tag.end())
                if end < 0:
                    out.append(sql[i:])
                    break
                i = end + len(tag.group(0))
                out.append(' ')
                continue
        out.append(char)
        i += 1
    return ''.join(out)


def _sql_statements(sql):
    """Строки SQL из ``RunSQL.sql`` (строка, список строк или пар (sql, params))."""
    if isinstance(sql, (list, tuple)):
        for item in sql:
            if isinstance(item, (list, tuple)):
                if item:
                    yield str(item[0])
            else:
                yield str(item)
    elif sql:
        yield str(sql)


def runsql_is_destructive(sql):
    """Прямой sql содержит DROP/RENAME/TRUNCATE вне комментариев и литералов."""
    return any(_DESTRUCTIVE_SQL_RE.search(_strip_sql(statement))
               for statement in _sql_statements(sql))


def _has_db_default(field):
    return getattr(field, 'db_default', NOT_PROVIDED) is not NOT_PROVIDED


def _column(field, name):
    bound = field.clone()
    bound.set_attributes_from_name(name)
    return bound.column


def _field_may_be_absent(field):
    """INSERT без этого поля не упадёт: nullable, db_default, M2M, генерируется БД."""
    return (field.null or _has_db_default(field) or field.many_to_many
            or isinstance(field, AutoFieldMixin)
            or getattr(field, 'generated', False))


def _model_state(state, app_label, model_name_lower):
    return state.models.get((app_label, model_name_lower))


def _state_only_removal_allowed(op, app_label, from_state):
    if isinstance(op, RemoveField):
        model = _model_state(from_state, app_label, op.model_name_lower)
        field = model.fields.get(op.name) if model else None
        return field is not None and _field_may_be_absent(field)
    if isinstance(op, DeleteModel):
        model = _model_state(from_state, app_label, op.name_lower)
        return model is not None and all(
            _field_may_be_absent(field) for field in model.fields.values())
    return True


def _op_models(op, app_label):
    """Модели, над которыми работает операция (ключи состояния)."""
    if isinstance(op, RenameModel):
        return {(app_label, op.old_name_lower)}
    if hasattr(op, 'model_name_lower'):
        return {(app_label, op.model_name_lower)}
    if hasattr(op, 'name_lower'):
        return {(app_label, op.name_lower)}
    return set()


def _destructive_by_type(op, app_label, from_state):
    if isinstance(op, (RemoveField, DeleteModel, RenameField, RenameModel,
                       AlterModelTable)):
        return True
    if isinstance(op, AlterField):
        model = from_state.models[app_label, op.model_name_lower]
        old, new = model.fields[op.name], op.field
        if old.many_to_many or new.many_to_many:
            return False
        if old.null and not new.null:
            return True
        return _column(old, op.name) != _column(new, op.name)
    if isinstance(op, AddField):
        field = op.field
        return not (field.many_to_many or field.null or _has_db_default(field)
                    or getattr(field, 'generated', False))
    return False


def _max_class(first, second):
    return first if SEVERITY[first] >= SEVERITY[second] else second


def _classify_separate(op, app_label, from_state, *, connection, new_models):
    result = 'unchecked' if connection is None else 'expanding'
    for state_op in op.state_operations:
        if not _state_only_removal_allowed(state_op, app_label, from_state):
            return 'forbidden'
    state = from_state
    for db_op in op.database_operations:
        to_state = state.clone()
        db_op.state_forwards(app_label, to_state)
        result = _max_class(result, classify_operation(
            db_op, app_label, state, to_state,
            connection=connection, new_models=new_models))
        state = to_state
    return result


def collect_sql(op, app_label, from_state, to_state, connection):
    """SQL схемной операции, как в sqlmigrate, но без выполнения.

    Свой редактор на операцию (``collect_sql=True, atomic=False``);
    результат — ``collected_sql`` плюс ``deferred_sql`` (отложенные индексы и
    FK). Редактор читает БД (имена ограничений), поэтому она должна быть в
    состоянии ``from_state``. Для RunPython/RunSQL не вызывается никогда.
    """
    if isinstance(op, (RunPython, RunSQL)):
        raise TypeError(f'{type(op).__name__} не прогоняется через database_forwards')
    with connection.schema_editor(collect_sql=True, atomic=False) as editor:
        op.database_forwards(app_label, editor, from_state, to_state)
        # До выхода: __exit__ дописывает deferred_sql в collected_sql.
        return [str(sql) for sql in [*editor.collected_sql, *editor.deferred_sql]]


def _only_relaxes_null(old, new):
    """AlterField, который только снимает NOT NULL (прочее — не из БД)."""
    if old.null or not new.null:
        return False
    ignored = {'null', *old.non_db_attrs}
    _name, old_path, old_args, old_kwargs = old.deconstruct()
    _name, new_path, new_args, new_kwargs = new.deconstruct()

    def db_kwargs(kwargs):
        return {key: value for key, value in kwargs.items() if key not in ignored}

    return (old_path == new_path and old_args == new_args
            and db_kwargs(old_kwargs) == db_kwargs(new_kwargs))


def _whitelisted(op, app_label, from_state):
    """Белый список расширяющих операций (спека, таблица классов)."""
    if isinstance(op, (CreateModel, AlterModelOptions, AlterModelManagers)):
        return True
    if isinstance(op, AddField):
        field = op.field
        if field.many_to_many:
            return True
        # FK по умолчанию db_index=True — не белый список.
        return ((field.null or _has_db_default(field))
                and not field.unique and not field.db_index)
    if isinstance(op, AlterField):
        model = from_state.models[app_label, op.model_name_lower]
        return _only_relaxes_null(model.fields[op.name], op.field)
    return False


def _classify_with_sql(op, app_label, from_state, to_state, connection):
    """Шаг 5 с connection: пустой SQL / белый список → expanding, иначе review."""
    try:
        sql = collect_sql(op, app_label, from_state, to_state, connection)
    except Exception:  # noqa: BLE001 — ошибка генерации SQL = «данные и блокировки»
        return 'review'
    if not sql:
        return 'expanding'
    return 'expanding' if _whitelisted(op, app_label, from_state) else 'review'


def classify_operation(op, app_label, from_state, to_state, *, connection=None,
                       new_models=frozenset()):
    """Класс операции: expanding | review | destructive | forbidden | unchecked.

    Порядок (спека, «Порядок классификации»):
    1. RunPython → review (код не исполняется); RunSQL — по тексту sql:
       DROP/RENAME/TRUNCATE → destructive, иначе review (на сервере, без
       connection, — unchecked: сервер перепроверяет только разрушающие);
    2. SeparateDatabaseAndState — максимум по database_operations и правило
       state_operations (удаление из состояния NOT NULL без db_default → forbidden);
    3. операция над моделью, созданной в проверяемом диапазоне → expanding;
    4. разрушающие по типу/состоянию → destructive;
    5. без connection (сервер) — всё остальное unchecked; с connection — по SQL.
    """
    if isinstance(op, RunPython):
        return 'review' if connection is not None else 'unchecked'
    if isinstance(op, RunSQL):
        if runsql_is_destructive(op.sql):
            return 'destructive'
        return 'review' if connection is not None else 'unchecked'
    if isinstance(op, SeparateDatabaseAndState):
        return _classify_separate(op, app_label, from_state,
                                  connection=connection, new_models=new_models)
    if _op_models(op, app_label) & new_models:
        return 'expanding'
    if _destructive_by_type(op, app_label, from_state):
        return 'destructive'
    if connection is None:
        return 'unchecked'
    return _classify_with_sql(op, app_label, from_state, to_state, connection)


def describe_operation(op):
    try:
        text = op.describe()
    except Exception:  # noqa: BLE001 — описание только для сообщения
        text = ''
    name = type(op).__name__
    return f'{name} ({text})' if text else name


def _track_new_models(op, app_label, new_models):
    if isinstance(op, CreateModel):
        new_models.add((app_label, op.name_lower))
    elif isinstance(op, RenameModel) and (app_label, op.old_name_lower) in new_models:
        new_models.add((app_label, op.new_name_lower))
    elif isinstance(op, SeparateDatabaseAndState):
        for db_op in op.database_operations:
            _track_new_models(db_op, app_label, new_models)


def classify_migration(migration, state, new_models, *, connection=None):
    """Классифицировать операции одной миграции.

    ``new_models`` (set) дополняется моделями, созданными в миграции.
    Возвращает (verdicts, состояние после миграции); ``state`` не меняется.
    """
    key = f'{migration.app_label}.{migration.name}'
    verdicts = []
    for op in migration.operations:
        to_state = state.clone()
        op.state_forwards(migration.app_label, to_state)
        verdict = classify_operation(
            op, migration.app_label, state, to_state,
            connection=connection, new_models=frozenset(new_models))
        verdicts.append((key, describe_operation(op), verdict))
        _track_new_models(op, migration.app_label, new_models)
        state = to_state
    return verdicts, state


def classify_migrations(migration_list, start_state, *, connection=None):
    """Классифицировать миграции по порядку; каждая видит состояние после предыдущих."""
    state = start_state.clone()
    new_models = set()
    verdicts = []
    for migration in migration_list:
        migration_verdicts, state = classify_migration(
            migration, state, new_models, connection=connection)
        verdicts.extend(migration_verdicts)
    return verdicts


def check_sequence(migration_list, start_state, connection, new_models, *,
                   checked=None):
    """CI: классифицировать миграцию по SQL, затем применить её к БД.

    Следующая миграция видит схему после предыдущей (редактор читает БД).
    ``checked`` — ключи 'app.migration', которые классифицируются (по
    умолчанию — все); остальные только применяются (нелокальные приложения
    в плане). ``new_models`` (set) дополняется. RunPython при применении
    исполняется — это обычный migrate в CI-БД.
    """
    from django.db.migrations.recorder import MigrationRecorder

    recorder = MigrationRecorder(connection)
    recorder.ensure_schema()
    state = start_state.clone()
    verdicts = []
    for migration in migration_list:
        key = f'{migration.app_label}.{migration.name}'
        if checked is None or key in checked:
            migration_verdicts, _after = classify_migration(
                migration, state, new_models, connection=connection)
            verdicts.extend(migration_verdicts)
        with connection.schema_editor(atomic=migration.atomic) as editor:
            state = migration.apply(state, editor)
        for app_label, name in (migration.replaces
                                or [(migration.app_label, migration.name)]):
            recorder.record_applied(app_label, name)
    return verdicts


# ── оценка ───────────────────────────────────────────────────────────────────

def evaluate(verdicts, approvals, *, manual_changed, server):
    """Нарушения по классам операций и отметкам головы."""
    findings = []
    for migration, operation, kind in verdicts:
        approval = approvals.get(migration)
        message = None
        if kind == 'forbidden':
            message = ('удаление поля/модели только из состояния, хотя в БД '
                       'колонка NOT NULL без db_default — INSERT нового кода '
                       'упадёт; отметка не разрешает (сначала null=True или '
                       'db_default отдельным релизом)')
        elif kind == 'destructive':
            if approval is None:
                message = (f'разрушающая операция без отметки — нужна строка '
                           f'«{migration} destructive-ok <причина>» в '
                           f'{APPROVALS_PATH} и ручной релиз (prepare → finish)')
            elif approval.kind != 'destructive-ok':
                message = (f'разрушающая операция: отметки {approval.kind} '
                           f'недостаточно, нужна destructive-ok')
            elif not server and not manual_changed:
                message = ('destructive-ok требует изменений в deploy/manual/ '
                           'в том же диапазоне — нужен файл в deploy/manual/ '
                           'с ручными шагами')
        elif kind == 'review':
            if approval is None:
                message = (f'нужна отметка «{migration} reviewed <причина>» в '
                           f'{APPROVALS_PATH} (данные/блокировки или операция '
                           f'вне белого списка)')
        if message:
            findings.append(Finding(migration, operation, kind, message))
    return findings


# ── загрузчик и диапазон ─────────────────────────────────────────────────────

def build_loader(connection=None):
    """Загрузчик миграций (с диска; без connection — без БД)."""
    from django.db.migrations.loader import MigrationLoader

    try:
        return MigrationLoader(connection, ignore_no_migrations=True)
    except Exception as exc:  # noqa: BLE001 — любой сбой разбора = не проверить
        raise CheckError(f'миграции не загружаются: {type(exc).__name__}: {exc}') from exc


def graph_findings(loader):
    """Конфликты (несколько листьев в приложении) — migrate их не примет."""
    return [
        Finding(app_label, 'граф миграций', 'conflict',
                f'несколько листьев: {", ".join(sorted(names))} — нужна '
                f'миграция слияния')
        for app_label, names in sorted(loader.detect_conflicts().items())
    ]


def head_plan(loader):
    """Все узлы графа в порядке применения (forwards_plan листьев)."""
    plan, seen = [], set()
    for leaf in sorted(loader.graph.leaf_nodes()):
        for node in loader.graph.forwards_plan(leaf):
            if node not in seen:
                seen.add(node)
                plan.append(node)
    return plan


def range_migrations(loader, added_nodes):
    """Добавленные миграции в порядке применения."""
    added = set(added_nodes)
    missing = sorted(added - set(loader.disk_migrations))
    if missing:
        raise CheckError('файлы не загружены как миграции: '
                         + ', '.join(f'{a}.{n}' for a, n in missing))
    plan = head_plan(loader)
    # Узел, заменённый squash-миграцией, загрузчик убирает из графа — молча
    # пропустить его нельзя (его операции не были бы проверены).
    dropped = sorted(added - set(plan))
    if dropped:
        raise CheckError('добавленные миграции заменены squash-миграцией и не '
                         'входят в план — проверка такой диапазон не поддерживает: '
                         + ', '.join(f'{a}.{n}' for a, n in dropped))
    return [loader.graph.nodes[node] for node in plan if node in added]


def base_state(loader, repo, base):
    """Состояние проекта по узлам, чьи файлы есть в base."""
    nodes = []
    for path in migration_files_at(repo, base):
        node = _node_for(path, repo)
        if node is not None and node in loader.graph.nodes:
            nodes.append(node)
    return loader.project_state(sorted(nodes), at_end=True)


def local_app_labels(repo):
    """Метки установленных приложений, чьи пакеты лежат в репозитории.

    Пакеты из окружения Python (venv может лежать внутри репозитория) не
    считаются локальными.
    """
    root = Path(repo).resolve()
    env_roots = {Path(prefix).resolve() for prefix in
                 (sys.prefix, sys.base_prefix, sys.exec_prefix)}
    labels = []
    for config in apps.get_app_configs():
        path = Path(config.path).resolve()
        if not path.is_relative_to(root):
            continue
        if any(path.is_relative_to(env) for env in env_roots):
            continue
        if {'site-packages', 'dist-packages'} & set(path.relative_to(root).parts):
            continue
        labels.append(config.label)
    return sorted(labels)


def _leaves_among(graph, nodes):
    """Узлы множества, у которых нет потомков в этом же множестве."""
    ancestors = set()
    for node in nodes:
        ancestors.update(ancestor for ancestor in graph.forwards_plan(node)
                         if ancestor != node)
    return sorted(set(nodes) - ancestors)


def base_targets(graph, local_labels, base_nodes):
    """Цели migrate «к состоянию базы» (решение плана 16).

    Нелокальное приложение (миграций в git нет) → его листья в графе;
    локальное → последняя миграция, чей файл есть в base (лист среди таких
    узлов графа); локальное без миграций в base (новое) → (app, None) = zero.
    """
    targets = []
    for app_label in sorted({app for app, _name in graph.nodes}):
        if app_label not in local_labels:
            targets.extend(sorted(graph.leaf_nodes(app_label)))
            continue
        in_base = {node for node in base_nodes
                   if node[0] == app_label and node in graph.nodes}
        if not in_base:
            targets.append((app_label, None))
            continue
        targets.extend(_leaves_among(graph, in_base))
    return targets


def _executor(connection):
    from django.db.migrations.executor import MigrationExecutor

    try:
        return MigrationExecutor(connection)
    except Exception as exc:  # noqa: BLE001 — любой сбой разбора = не проверить
        raise CheckError(f'миграции не загружаются: {type(exc).__name__}: {exc}') from exc


def _node_names(nodes):
    return ', '.join(f'{app}.{name}' for app, name in sorted(nodes)) or '—'


def migrate_to_base(repo, base, connection):
    """Привести БД к состоянию base (свежую — вперёд, мигрированную — откатом)."""
    executor = _executor(connection)
    graph = executor.loader.graph
    executor.loader.check_consistent_history(connection)
    if is_bootstrap(repo, base):
        targets = graph.leaf_nodes()
    else:
        base_nodes = {_node_for(path, repo)
                      for path in migration_files_at(repo, base)} - {None}
        targets = base_targets(graph, set(local_app_labels(repo)), base_nodes)
    plan = executor.migration_plan(targets)
    backwards = [item for item in plan if item[1]]
    if backwards and len(backwards) != len(plan):
        # Django не принимает смешанный план: сначала откат, затем вперёд.
        executor.migrate(targets, plan=backwards)
        executor = _executor(connection)
    executor.migrate(targets)
    return targets


def ci_verdicts(repo, added_nodes, connection):
    """CI: (verdicts, findings графа). БД должна быть в состоянии базы."""
    executor = _executor(connection)
    loader = executor.loader
    conflicts = graph_findings(loader)
    if conflicts:
        return [], conflicts
    range_migrations(loader, added_nodes)  # не загружены / заменены squash → 2
    local = set(local_app_labels(repo))
    plan = executor.migration_plan(loader.graph.leaf_nodes())
    if any(backwards for _migration, backwards in plan):
        raise CheckError('план миграций содержит откат — БД не в состоянии базы')
    local_plan = {(m.app_label, m.name) for m, _b in plan if m.app_label in local}
    added = set(added_nodes)
    if local_plan != added:
        raise CheckError(
            'БД не в состоянии базы (сначала --migrate-to-base --base <base>): '
            f'в плане, но не добавлены: {_node_names(local_plan - added)}; '
            f'добавлены, но не в плане (уже применены?): '
            f'{_node_names(added - local_plan)}')
    applied = sorted(node for node in loader.applied_migrations
                     if node in loader.graph.nodes)
    start_state = loader.project_state(applied, at_end=True)
    verdicts = check_sequence(
        [migration for migration, _b in plan], start_state, connection, set(),
        checked={f'{app}.{name}' for app, name in added})
    return verdicts, []


# ── CLI ──────────────────────────────────────────────────────────────────────

def _err(line):
    print(line, file=sys.stderr)


def _report(findings):
    for finding in findings:
        _err(f'{finding.migration}: {finding.operation}: {finding.message}')
    return 1 if findings else 0


def build_parser():
    parser = argparse.ArgumentParser(
        prog='check_migrations.py',
        description='Проверка миграций диапазона base..head.')
    parser.add_argument('--base', help='SHA базы сравнения')
    parser.add_argument('--head', help='SHA проверяемого коммита')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--server', action='store_true',
                       help='серверный режим: без БД, только разрушающие')
    modes.add_argument('--migrate-to-base', action='store_true',
                       help='привести БД к состоянию --base (CI)')
    modes.add_argument('--list-local-apps', action='store_true',
                       help='метки локальных приложений, по строке')
    modes.add_argument('--check-packages', action='store_true',
                       help='у локальных приложений с моделями есть '
                            'migrations/__init__.py')
    parser.add_argument('--repo', help='корень репозитория (по умолчанию — '
                                       'родитель каталога deploy/)')
    return parser


def run_check(args, repo):
    if not args.base or not args.head:
        raise CheckError('нужны --base и --head')
    base = resolve_commit(repo, args.base)
    head = resolve_commit(repo, args.head)

    findings = []
    added, changed = migration_file_changes(repo, base, head)
    for path in changed:
        findings.append(Finding(
            _display_name(path, repo), f'файл {path}', 'file',
            'изменён или удалён существующий файл миграции — прод её уже '
            'применил; нужна новая миграция'))

    base_text = git_file_text(repo, base, APPROVALS_PATH)
    head_text = git_file_text(repo, head, APPROVALS_PATH) or ''
    approvals, approval_errors = parse_approvals(
        head_text, known_lines=base_prefix_lines(base_text, head_text))
    for message in approval_errors + approvals_append_only(base_text, head_text):
        findings.append(Finding(APPROVALS_PATH, 'отметки', 'approvals', message))

    loader = None
    if args.server:
        # Всегда: разбор всех файлов и согласованность графа — без БД.
        loader = build_loader(None)
        findings.extend(graph_findings(loader))

    if is_bootstrap(repo, base):
        _err(f'bootstrap: в базе {base[:12]} нет {BOOTSTRAP_MARKER} — текущий '
             f'набор миграций принят за базовую линию; проверены только файлы '
             f'и отметки')
        return _report(findings)
    if not added:
        return _report(findings)

    added_nodes = []
    for path in added:
        node = _node_for(path, repo)
        if node is None:
            _report(findings)
            raise CheckError(f'{path}: приложение не установлено '
                             f'(нет в INSTALLED_APPS по этому пути)')
        added_nodes.append(node)

    if args.server:
        migration_list = range_migrations(loader, added_nodes)
        verdicts = classify_migrations(migration_list,
                                       base_state(loader, repo, base))
    else:
        from django.db import connection

        verdicts, conflicts = ci_verdicts(repo, added_nodes, connection)
        if conflicts:
            findings.extend(conflicts)
            return _report(findings)

    findings.extend(evaluate(
        verdicts, approvals,
        manual_changed=manual_changed(repo, base, head), server=args.server))
    code = _report(findings)
    if code == 0:
        print(f'check_migrations: ок, добавлено миграций: {len(added_nodes)}')
    return code


def run_migrate_to_base(args, repo):
    if not args.base:
        raise CheckError('нужен --base')
    from django.db import connection

    base = resolve_commit(repo, args.base)
    migrate_to_base(repo, base, connection)
    print(f'check_migrations: БД в состоянии базы {base[:12]}')
    return 0


def run_list_local_apps(repo):
    for label in local_app_labels(repo):
        print(label)
    return 0


def run_check_packages(repo):
    findings = []
    local = set(local_app_labels(repo))
    for config in apps.get_app_configs():
        if config.label not in local:
            continue
        path = Path(config.path)
        has_models = ((path / 'models.py').is_file()
                      or (path / 'models' / '__init__.py').is_file())
        if has_models and not (path / 'migrations' / '__init__.py').is_file():
            findings.append(Finding(
                config.label, 'пакет', 'package',
                'есть модели, но нет migrations/__init__.py — makemigrations '
                'и migrate приложение не увидят'))
    return _report(findings)


def main(argv=None):
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    repo = Path(args.repo).resolve() if args.repo else REPO_ROOT
    try:
        if args.migrate_to_base:
            return run_migrate_to_base(args, repo)
        if args.list_local_apps:
            return run_list_local_apps(repo)
        if args.check_packages:
            return run_check_packages(repo)
        return run_check(args, repo)
    except CheckError as exc:
        _err(f'ошибка: {exc}')
        return 2
    except Exception as exc:  # noqa: BLE001 — любой сбой = выход 2, не 1
        _err(f'внутренняя ошибка: {type(exc).__name__}: {exc}')
        return 2


if __name__ == '__main__':
    for _stream in (sys.stdout, sys.stderr):
        _stream.reconfigure(encoding='utf-8', errors='replace')
    sys.path.insert(0, str(REPO_ROOT))
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'cargo.settings')
    import django

    django.setup()
    sys.exit(main())
