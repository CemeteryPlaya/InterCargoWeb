import hashlib
from io import StringIO

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Group
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from myprofile.permissions import GROUP_ADMIN_FULL, ensure_admin_groups
from ops.access import can_use_mcp
from ops.models import ErrorEvent, McpCallLog, McpToken
from register.models import UserProfile

User = get_user_model()


def make_user(username, role='', **kw):
    user = User.objects.create_user(username=username, password='pw-test-123', **kw)
    if role:
        UserProfile.objects.update_or_create(user=user, defaults={'role': role})
    return user


class TokenTests(TestCase):
    def test_issue_returns_raw_once_and_stores_hash(self):
        user = make_user('boss', UserProfile.ROLE_MAIN_ADMIN)
        token, raw = McpToken.issue(user, 'laptop')
        token.refresh_from_db()
        self.assertEqual(token.token_hash, hashlib.sha256(raw.encode()).hexdigest())
        self.assertEqual(token.prefix, raw[:8])
        for field in ('name', 'token_hash', 'prefix'):
            self.assertNotIn(raw, getattr(token, field))
        self.assertFalse(token.allow_actions)

    def test_authenticate(self):
        user = make_user('boss', UserProfile.ROLE_MAIN_ADMIN)
        token, raw = McpToken.issue(user, 'laptop')
        self.assertEqual(McpToken.authenticate(raw), token)
        self.assertIsNone(McpToken.authenticate(raw + 'x'))
        self.assertIsNone(McpToken.authenticate(''))
        token.revoked_at = timezone.now()
        token.save()
        self.assertIsNone(McpToken.authenticate(raw))
        self.assertTrue(token.is_revoked)

    def test_issue_with_instance_saves_single_row(self):
        user = make_user('boss', UserProfile.ROLE_MAIN_ADMIN)
        obj = McpToken(name='n')
        token, raw = McpToken.issue(user, 'n', True, instance=obj)
        self.assertIs(token, obj)
        self.assertEqual(McpToken.objects.count(), 1)
        self.assertTrue(McpToken.objects.get().allow_actions)

    def test_defaults(self):
        e = ErrorEvent.objects.create(fingerprint='a' * 40, logger='x', level='ERROR')
        self.assertEqual((e.count, e.count_at_last_alert, e.process), (1, 0, 'other'))
        self.assertTrue(McpCallLog.objects.create(tool='t').pk)


class CanUseMcpTests(TestCase):
    def test_can_use_mcp(self):
        self.assertTrue(can_use_mcp(User.objects.create_superuser('su', password='x')))
        self.assertTrue(can_use_mcp(make_user('ma', UserProfile.ROLE_MAIN_ADMIN)))
        self.assertFalse(can_use_mcp(make_user('dir', UserProfile.ROLE_DIRECTOR)))
        self.assertFalse(can_use_mcp(make_user('plain')))
        self.assertFalse(can_use_mcp(make_user('off', UserProfile.ROLE_MAIN_ADMIN, is_active=False)))
        self.assertFalse(can_use_mcp(AnonymousUser()))
        self.assertFalse(can_use_mcp(None))


class AdminTests(TestCase):
    def setUp(self):
        ensure_admin_groups()
        self.group = Group.objects.get(name=GROUP_ADMIN_FULL)

    def _login(self, username, role):
        user = make_user(username, role, is_staff=True)
        user.groups.add(self.group)
        self.client.force_login(user)
        return user

    def test_admin_forbidden_for_director(self):
        self._login('dir', UserProfile.ROLE_DIRECTOR)
        for name in ('ops_mcptoken_changelist', 'ops_mcptoken_add', 'ops_errorevent_changelist'):
            self.assertEqual(self.client.get(reverse(f'admin:{name}')).status_code, 403, name)

    def test_admin_ok_for_main_admin(self):
        self._login('ma', UserProfile.ROLE_MAIN_ADMIN)
        self.assertEqual(self.client.get(reverse('admin:ops_mcptoken_changelist')).status_code, 200)
        self.assertEqual(self.client.get(reverse('admin:ops_errorevent_changelist')).status_code, 200)
        self.assertEqual(self.client.get(reverse('admin:ops_mcpcalllog_changelist')).status_code, 200)

    def test_admin_add_shows_key_once(self):
        user = self._login('ma', UserProfile.ROLE_MAIN_ADMIN)
        resp = self.client.post(
            reverse('admin:ops_mcptoken_add'), {'name': 'laptop'}, follow=True)
        self.assertEqual(resp.status_code, 200)
        token = McpToken.objects.get()
        self.assertEqual(token.user, user)
        texts = [str(m) for m in resp.context['messages']]
        raw = next(t for t in texts if 'Скопируйте' in t).rsplit(': ', 1)[1].strip()
        self.assertEqual(McpToken.authenticate(raw), token)
        again = self.client.get(reverse('admin:ops_mcptoken_changelist'))
        self.assertNotContains(again, raw)
        self.assertNotContains(again, token.token_hash)

    def test_admin_add_creates_single_row(self):
        self._login('ma', UserProfile.ROLE_MAIN_ADMIN)
        self.client.post(reverse('admin:ops_mcptoken_add'), {'name': 'x', 'allow_actions': 'on'})
        self.assertEqual(McpToken.objects.count(), 1)
        self.assertTrue(McpToken.objects.get().allow_actions)

    def test_revoke_action(self):
        user = self._login('ma', UserProfile.ROLE_MAIN_ADMIN)
        token, raw = McpToken.issue(user, 'k')
        self.client.post(reverse('admin:ops_mcptoken_changelist'),
                         {'action': 'revoke_tokens', '_selected_action': [token.pk]})
        self.assertIsNone(McpToken.authenticate(raw))


class IssueTokenCommandTests(TestCase):
    def test_issue_token_command_prints_only_key(self):
        make_user('ma', UserProfile.ROLE_MAIN_ADMIN)
        out, err = StringIO(), StringIO()
        call_command('ops_issue_token', user='ma', name='pc', stdout=out, stderr=err)
        raw = out.getvalue().strip()
        self.assertTrue(raw and ' ' not in raw and '\n' not in raw)
        self.assertEqual(out.getvalue(), raw + '\n')
        self.assertEqual(McpToken.authenticate(raw).name, 'pc')

    def test_allow_actions_flag(self):
        make_user('ma', UserProfile.ROLE_MAIN_ADMIN)
        call_command('ops_issue_token', user='ma', name='pc', allow_actions=True,
                     stdout=StringIO(), stderr=StringIO())
        self.assertTrue(McpToken.objects.get().allow_actions)

    def test_issue_token_command_rejects_director(self):
        make_user('dir', UserProfile.ROLE_DIRECTOR)
        with self.assertRaises(CommandError):
            call_command('ops_issue_token', user='dir', name='pc',
                         stdout=StringIO(), stderr=StringIO())
        with self.assertRaises(CommandError):
            call_command('ops_issue_token', user='nobody', name='pc',
                         stdout=StringIO(), stderr=StringIO())
        self.assertEqual(McpToken.objects.count(), 0)


class FixRound1ModelTests(TestCase):
    def test_authenticate_inactive_user(self):
        user = make_user('boss', UserProfile.ROLE_MAIN_ADMIN)
        _t, raw = McpToken.issue(user, 'k')
        user.is_active = False
        user.save()
        self.assertIsNone(McpToken.authenticate(raw))

    def test_admin_existing_token_not_editable(self):
        from django.test import RequestFactory
        from django.contrib.admin.sites import site
        user = User.objects.create_superuser('su', password='x')
        token, _raw = McpToken.issue(user, 'k')
        ma = site._registry[McpToken]
        req = RequestFactory().get('/')
        req.user = user
        self.assertFalse(ma.has_change_permission(req, token))
        self.assertTrue(ma.has_change_permission(req))
        self.assertTrue(ma.has_view_permission(req, token))

    def test_app_verbose_name_lazy(self):
        from django.apps import apps
        self.assertEqual(str(apps.get_app_config('ops').verbose_name), 'Ops (MCP, ошибки)')
