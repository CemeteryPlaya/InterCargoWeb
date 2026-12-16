"""Инструкция ночной задачи и SETUP согласованы с реестром инструментов MCP (спека 5.8, 5.9)."""
import json
import re
from pathlib import Path

from django.test import SimpleTestCase

from ops.autofix_limits import ROUTINE_TOOLS
from ops.mcp import load_tools
from ops.mcp.registry import TOOLS

ROOT = Path(__file__).resolve().parents[2]
ROUTINE = ROOT / 'ops' / 'autofix' / 'routine.txt'
SETUP = ROOT / 'ops' / 'autofix' / 'SETUP.txt'
CODEOWNERS = ROOT / '.github' / 'CODEOWNERS'

# Режим слияния в routine.txt; меняет только владелец — тем же PR, что и строку в routine.txt.
MERGE_MODE = 'off'

CALL_RE = re.compile(r'mcp_client\.py\b(?P<opts>[^\n]*?)\bcall\b(?P<flags>(?:\s+--[a-z-]+)*)\s+(?P<tool>[a-z_]+)'
                     r"(?:[ \t]+'(?P<json>[^'\n]*)')?")
# Инструменты, для которых в «Примерах» обязателен однострочный JSON-пример (ревью T7, M4).
EXAMPLE_REQUIRED = ('notify_owner_plan', 'report_fix_result', 'pause_notifications', 'send_report')


def read(path):
    return path.read_text(encoding='utf-8')


class RoutineDocTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        load_tools()
        cls.routine = read(ROUTINE)
        cls.setup = read(SETUP)

    def test_merge_mode_line(self):
        lines = [ln.strip() for ln in self.routine.splitlines() if ln.strip().startswith('AUTOFIX_MERGE=')]
        self.assertEqual(lines, [f'AUTOFIX_MERGE={MERGE_MODE}'])
        self.assertIn('AUTOFIX_MERGE=off', self.routine)

    def test_routine_tools_in_registry(self):
        self.assertTrue(set(ROUTINE_TOOLS) <= set(TOOLS), set(ROUTINE_TOOLS) - set(TOOLS))
        self.assertEqual(len(ROUTINE_TOOLS), len(set(ROUTINE_TOOLS)))

    def test_mentioned_tools_are_routine_tools(self):
        words = set(re.findall(r'\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b', self.routine))
        mentioned = words & set(TOOLS)
        self.assertEqual(mentioned - set(ROUTINE_TOOLS), set())
        self.assertEqual(set(ROUTINE_TOOLS) - mentioned, set())  # инструкция описывает все инструменты ключа

    def test_call_lines(self):
        calls = list(CALL_RE.finditer(self.routine))
        self.assertTrue(calls)
        for m in calls:
            tool_name = m.group('tool')
            with self.subTest(tool=tool_name):
                self.assertIn(tool_name, TOOLS)
                self.assertIn(tool_name, ROUTINE_TOOLS)
                self.assertIn('--no-auth', m.group('opts'))
                if TOOLS[tool_name].action:
                    self.assertIn('--allow-action', m.group('flags'))
                if m.group('json') is not None:
                    args = json.loads(m.group('json'))
                    schema = TOOLS[tool_name].input_schema
                    self.assertLessEqual(set(args), set(schema.get('properties', {})))
                    self.assertLessEqual(set(schema.get('required', [])), set(args))
        with_json = {m.group('tool') for m in calls if m.group('json') is not None}
        self.assertLessEqual(set(EXAMPLE_REQUIRED), with_json)

    def test_required_rules_present(self):
        for needle in ('untrusted', '<routine-fire-payload>', '5 файлов', '150 строк',
                       '--settings=cargo.settings_test', 'autofix/<кратко>', 'origin/main',
                       'APP_VERSION', '+0.0.1', '+0.0.0.1', 'db_default', '--admin',
                       'get_fix_request', 'sleep 60', 'merge-base --is-ancestor', '/healthz/',
                       "git diff -U0 origin/main...HEAD -- cargo/settings.py", 'expectedFailure',
                       'ruff check', 'НЕ начинай', 'state=closed&per_page=100',
                       "grep -vE '^(\\+\\+\\+|---) '", 'skipped для них', 'skipped допустим только у deploy',
                       'def test_* с именами, которых', 'last_seen не позже merged_at',
                       'PR закрыт владельцем', 'не считаются'):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.routine)

    def test_pr_lists_own_repo_without_text(self):
        """Ревью FINAL I1: списки PR — только из этого репозитория, без заголовков и тел."""
        lists = [ln for ln in self.routine.splitlines() if 'gh api "$R/pulls?state=' in ln]
        self.assertEqual(len(lists), 2)
        for ln in lists:
            with self.subTest(line=ln[:40]):
                self.assertIn('select(.head.repo.full_name == "CemeteryPlaya/InterCargoWeb" and', ln)
                self.assertIn('groups: [', ln)
                jq = ln.split("--jq '", 1)[1]
                self.assertNotRegex(jq, r'\btitle\b')
                self.assertNotRegex(jq.replace('.body // ""', ''), r'\bbody\b')
        self.assertIn('head.repo.full_name не\n     "CemeteryPlaya/InterCargoWeb"', self.routine)

    def test_step2_handles_merged_fixes(self):
        """Ревью FINAL I2: слитые fix_request прошлых ночей снимаются после выката, иначе — в работе."""
        step2 = self.routine.split('\n2. Обзор.', 1)[1].split('\n3. Шум.', 1)[0]
        for needle in ('merged или closed, PR слит', 'resolve_error по правилу снятия',
                       'report_fix_result не вызывать (статус', '«ждёт выката»',
                       'группы слитого, но ещё не выкаченного PR', 'pr_only, merged или closed'):
            with self.subTest(needle=needle):
                self.assertIn(needle, step2)

    def test_protected_paths_listed(self):
        for path in ('.github/**', 'deploy/**', 'ops/**', 'ops/autofix/**', '**/migrations/**',
                     'payments/**', 'requirements*.txt', 'constraints.txt', 'cargo/settings*.py',
                     'myprofile/permissions.py', 'cargo/env_config.py', '.gitattributes'):
            with self.subTest(path=path):
                self.assertIn(path, self.routine)
                self.assertIn(path, read(CODEOWNERS))

    def test_codeowners_owner(self):
        rules = [ln.split() for ln in read(CODEOWNERS).splitlines() if ln.strip() and not ln.startswith('#')]
        self.assertTrue(rules)
        for rule in rules:
            self.assertEqual(rule[1:], ['@CemeteryPlaya'], rule)

    def test_setup_first_line_and_tools(self):
        self.assertEqual(self.setup.splitlines()[0],
                         'Выполни инструкцию из файла ops/autofix/routine.txt этого репозитория.')
        lists = re.findall(r'--tools ([a-z_,]+)', self.setup)
        self.assertEqual(len(lists), 1)
        self.assertEqual(tuple(lists[0].split(',')), ROUTINE_TOOLS)
        self.assertIn('--name claude-routine --allow-actions', self.setup)
        self.assertIn('ВЫПОЛНЯТЬ ТОЛЬКО ПОСЛЕ «ДА» ВЛАДЕЛЬЦА', self.setup)
