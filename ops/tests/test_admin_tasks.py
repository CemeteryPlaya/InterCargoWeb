from datetime import timedelta

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import RequestFactory, TestCase
from django.utils import timezone
from django_q.models import Schedule

from ops.admin import ErrorEventAdmin, McpCallLogAdmin, McpTokenAdmin
from ops.models import ErrorEvent, McpCallLog, McpToken
from ops.tasks import prune_old_records
from register.models import UserProfile

User = get_user_model()


def make_event(fp, **kw):
    return ErrorEvent.objects.create(fingerprint=fp * 40, logger='l', level='ERROR', **kw)


class PruneTests(TestCase):
    def test_prune_only_old_and_resolved(self):
        now = timezone.now()
        old = now - timedelta(days=100)
        old_call = McpCallLog.objects.create(tool='x')
        new_call = McpCallLog.objects.create(tool='y')
        McpCallLog.objects.filter(pk=old_call.pk).update(created_at=old)
        old_resolved = make_event('a', resolved_at=old)
        new_resolved = make_event('b', resolved_at=now - timedelta(days=1))
        old_open = make_event('c', first_seen=old, last_seen=old)
        self.assertEqual(prune_old_records(), {'calls': 1, 'errors': 1})
        self.assertFalse(McpCallLog.objects.filter(pk=old_call.pk).exists())
        self.assertTrue(McpCallLog.objects.filter(pk=new_call.pk).exists())
        self.assertFalse(ErrorEvent.objects.filter(pk=old_resolved.pk).exists())
        self.assertTrue(ErrorEvent.objects.filter(pk=new_resolved.pk).exists())
        self.assertTrue(ErrorEvent.objects.filter(pk=old_open.pk).exists())

    def test_schedule_created(self):
        call_command('setup_background_schedules', verbosity=0)
        self.assertTrue(Schedule.objects.filter(func='ops.tasks.prune_old_records').exists())


class AdminTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_user('boss', password='x')
        UserProfile.objects.update_or_create(
            user=self.boss, defaults={'role': UserProfile.ROLE_MAIN_ADMIN})
        self.super = User.objects.create_user('su', password='x', is_staff=True, is_superuser=True)
        self.other = User.objects.create_user('o', password='x', is_staff=True)
        UserProfile.objects.update_or_create(
            user=self.other, defaults={'role': UserProfile.ROLE_DIRECTOR})
        self.rf = RequestFactory()

    def req(self, user):
        r = self.rf.get('/admin/')
        r.user = user
        return r

    def test_call_log_read_only(self):
        a = McpCallLogAdmin(McpCallLog, admin.site)
        r = self.req(self.boss)
        self.assertTrue(a.has_view_permission(r))
        self.assertTrue(a.has_module_permission(r))
        self.assertFalse(a.has_add_permission(r))
        self.assertFalse(a.has_change_permission(r))
        self.assertFalse(a.has_delete_permission(r))

    def test_access_only_can_use_mcp(self):
        for cls, model in ((McpCallLogAdmin, McpCallLog), (ErrorEventAdmin, ErrorEvent),
                           (McpTokenAdmin, McpToken)):
            a = cls(model, admin.site)
            for user in (self.boss, self.super):
                self.assertTrue(a.has_view_permission(self.req(user)))
            r = self.req(self.other)
            self.assertFalse(a.has_view_permission(r))
            self.assertFalse(a.has_module_permission(r))
            self.assertFalse(a.has_change_permission(r))

    def test_error_filter_and_action(self):
        a = ErrorEventAdmin(ErrorEvent, admin.site)
        r = self.req(self.boss)
        openev = make_event('a')
        done = make_event('b', resolved_at=timezone.now() - timedelta(days=1))
        stamp = done.resolved_at
        self.assertTrue(a.has_change_permission(r))
        self.assertFalse(a.has_add_permission(r))
        self.assertFalse(a.has_delete_permission(r))
        flt = next(f for f in a.list_filter if not isinstance(f, str))
        f = flt(r, {'resolved': ['open']}, ErrorEvent, a)
        self.assertEqual(list(f.queryset(r, ErrorEvent.objects.all())), [openev])
        f = flt(r, {'resolved': ['resolved']}, ErrorEvent, a)
        self.assertEqual(list(f.queryset(r, ErrorEvent.objects.all())), [done])
        r.session = {}
        r._messages = type('M', (), {'add': lambda *a, **k: None})()
        a.mark_resolved(r, ErrorEvent.objects.all())
        openev.refresh_from_db()
        done.refresh_from_db()
        self.assertIsNotNone(openev.resolved_at)
        self.assertEqual(done.resolved_at, stamp)

    def test_error_admin_readonly_except_resolved(self):
        a = ErrorEventAdmin(ErrorEvent, admin.site)
        ro = a.get_readonly_fields(self.req(self.boss), make_event('z'))
        self.assertNotIn('resolved_at', ro)
        for name in ('message', 'traceback', 'count', 'fingerprint', 'last_alert_at'):
            self.assertIn(name, ro)

    def test_changelist_pages(self):
        self.client.force_login(self.boss)
        # is_staff нужен для входа в админку
        User.objects.filter(pk=self.boss.pk).update(is_staff=True)
        for name in ('mcpcalllog', 'errorevent', 'mcptoken'):
            r = self.client.get(f'/admin/ops/{name}/')
            self.assertEqual(r.status_code, 200, name)
