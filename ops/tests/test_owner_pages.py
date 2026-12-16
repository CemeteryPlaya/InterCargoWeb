"""Страницы владельца: «Стоп» исправления и решение по удержанной паузе."""
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from ops.models import FixRequest, NotificationPause
from register.models import UserProfile

User = get_user_model()
S = FixRequest.Status
O = NotificationPause.Outcome


class Base(TestCase):
    def setUp(self):
        self.boss = User.objects.create_user('boss', password='pw-test-123')
        UserProfile.objects.update_or_create(
            user=self.boss, defaults={'role': UserProfile.ROLE_MAIN_ADMIN})
        self.staff = User.objects.create_user('clerk', password='pw-test-123', is_staff=True)
        for target in ('ops.alerts.edit_owner_messages', 'ops.alerts.send_owner'):
            p = mock.patch(target, return_value=[])
            p.start()
            self.addCleanup(p.stop)
        self.fix = FixRequest.objects.create(summary='<b>sum</b>', plan='plan', version='1.0',
                                             status=S.PENDING)
        now = timezone.now()
        self.pause = NotificationPause.objects.create(
            reason='deploy', started_at=now, until=now, outcome=O.HELD, held_recipients=7)
        self.fix_url = reverse('ops_fix_stop', args=[self.fix.pk])
        self.pause_url = reverse('ops_pause_decide', args=[self.pause.pk])


class AccessTests(Base):
    def test_urls(self):
        self.assertEqual(self.fix_url, f'/ops/fix/{self.fix.pk}/stop/')
        self.assertEqual(self.pause_url, f'/ops/pause/{self.pause.pk}/')

    def test_anonymous_redirected_to_login(self):
        for url in (self.fix_url, self.pause_url):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 302)
            self.assertIn('next=', r['Location'])

    def test_staff_without_role_forbidden(self):
        self.client.force_login(self.staff)
        for url in (self.fix_url, self.pause_url):
            self.assertEqual(self.client.get(url).status_code, 403)
            self.assertEqual(self.client.post(url).status_code, 403)
        self.fix.refresh_from_db()
        self.assertEqual(self.fix.status, S.PENDING)

    def test_unknown_ids_404(self):
        self.client.force_login(self.boss)
        self.assertEqual(self.client.get('/ops/fix/99999/stop/').status_code, 404)
        self.assertEqual(self.client.get('/ops/pause/99999/').status_code, 404)

    def test_post_without_csrf_forbidden(self):
        c = Client(enforce_csrf_checks=True)
        c.force_login(self.boss)
        self.assertEqual(c.post(self.fix_url).status_code, 403)
        self.fix.refresh_from_db()
        self.assertEqual(self.fix.status, S.PENDING)


class FixPageTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.boss)

    def test_get_card_escapes_text(self):
        r = self.client.get(self.fix_url)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, '&lt;b&gt;sum&lt;/b&gt;')
        self.assertNotContains(r, '<b>sum</b>')
        self.assertContains(r, 'csrfmiddlewaretoken')

    def test_post_stops(self):
        r = self.client.post(self.fix_url)
        self.assertEqual(r.status_code, 200)
        self.fix.refresh_from_db()
        self.assertEqual(self.fix.status, S.STOPPED)
        self.assertEqual(self.fix.stopped_by, 'web:boss')

    def test_repeat_shows_current_status(self):
        self.client.post(self.fix_url)
        r = self.client.post(self.fix_url)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, S.STOPPED.label)
        self.assertNotContains(r, 'name="csrfmiddlewaretoken"')

    def test_stop_page_works_when_bot_down(self):
        with mock.patch('ops.alerts.edit_owner_messages', side_effect=RuntimeError('down')), \
                mock.patch('ops.alerts._bot_api_send', return_value=None):
            self.client.post(self.fix_url)
        self.fix.refresh_from_db()
        self.assertEqual(self.fix.status, S.STOPPED)

    def test_stop_works_when_bot_api_raises(self):
        with mock.patch('ops.alerts._bot_api_send', side_effect=RuntimeError('down')):
            self.client.post(self.fix_url)
        self.fix.refresh_from_db()
        self.assertEqual(self.fix.status, S.STOPPED)


class PausePageTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.boss)

    def test_get_card(self):
        r = self.client.get(self.pause_url)
        self.assertContains(r, 'deploy')
        self.assertContains(r, 'value="send"')
        self.assertContains(r, 'value="drop"')

    def test_send_and_drop(self):
        r = self.client.post(self.pause_url, {'action': 'send'})
        self.assertEqual(r.status_code, 200)
        self.pause.refresh_from_db()
        self.assertEqual(self.pause.outcome, O.OWNER_SENT)
        # повтор: исход не меняется, форма скрыта
        r = self.client.post(self.pause_url, {'action': 'drop'})
        self.pause.refresh_from_db()
        self.assertEqual(self.pause.outcome, O.OWNER_SENT)
        self.assertNotContains(r, 'value="drop"')

    def test_drop(self):
        self.client.post(self.pause_url, {'action': 'drop'})
        self.pause.refresh_from_db()
        self.assertEqual(self.pause.outcome, O.OWNER_DROPPED)

    def test_bad_action(self):
        r = self.client.post(self.pause_url, {'action': 'x'})
        self.assertEqual(r.status_code, 200)
        self.pause.refresh_from_db()
        self.assertEqual(self.pause.outcome, O.HELD)
