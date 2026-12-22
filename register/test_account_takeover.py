"""Сброс пароля и одобрение заявки нельзя обратить против чужого аккаунта (12.2026)."""
from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.urls import reverse

from register.models import PasswordResetCode, PendingRegistration, PickupPoint, UserProfile

NEW = {'password': 'hacked1', 'password_confirm': 'hacked1'}


class ResetTakeoverTests(TestCase):
    def setUp(self):
        self.attacker = User.objects.create_user('ATTACKER', email='a@e.com', password='old')
        self.victim = User.objects.create_user('VICTIM', email='v@e.com', password='old')
        self.client = Client()

    def _request(self, login):
        self.assertEqual(
            self.client.post(reverse('password_reset'), {'identifier': login}).status_code, 200)

    def _verify_own_code(self):
        self._request('ATTACKER')
        code = PasswordResetCode.objects.get(user=self.attacker).code
        self.assertEqual(
            self.client.post(reverse('password_reset_verify'), {'code': code}).status_code, 200)

    def _victim_password_kept(self):
        self.victim.refresh_from_db()
        return self.victim.check_password('old')

    def test_own_code_does_not_open_another_account(self):
        self._verify_own_code()
        self._request('VICTIM')
        resp = self.client.post(reverse('password_reset_set_password'), NEW)
        self.assertEqual(resp.status_code, 400)
        self.assertTrue(self._victim_password_kept())

    def test_confirmation_is_bound_to_the_account(self):
        self._verify_own_code()
        session = self.client.session
        session['reset_user_id'] = self.victim.id   # любой другой путь подмены
        session.save()
        resp = self.client.post(reverse('password_reset_set_password'), NEW)
        self.assertEqual(resp.status_code, 400)
        self.assertTrue(self._victim_password_kept())

    def test_old_session_flag_is_not_accepted(self):
        session = self.client.session
        session['reset_user_id'], session['reset_verified'] = self.victim.id, True
        session.save()
        resp = self.client.post(reverse('password_reset_set_password'), NEW)
        self.assertEqual(resp.status_code, 400)

    def test_normal_reset_works_once(self):
        self._verify_own_code()
        url = reverse('password_reset_set_password')
        self.assertEqual(self.client.post(url, NEW).status_code, 200)
        self.attacker.refresh_from_db()
        self.assertTrue(self.attacker.check_password('hacked1'))
        self.assertEqual(self.client.post(url, NEW).status_code, 400)


class ApproveByLinkTests(TestCase):
    def setUp(self):
        hr = User.objects.create_user('HR1', password='p')
        UserProfile.objects.create(user=hr, phone='', is_hr=True)
        pickup = PickupPoint.objects.create(address='a', premise_name='b')
        self.reg = PendingRegistration.objects.create(
            login='NEW1234', phone='1', pickup=pickup, password='secret1')
        self.url = reverse('approve_registration', args=[self.reg.id])
        self.client = Client(enforce_csrf_checks=True)
        self.client.force_login(hr)

    def test_link_does_not_approve(self):
        self.assertRedirects(self.client.get(self.url), reverse('confirm'))
        self.assertFalse(User.objects.filter(username='NEW1234').exists())

    def test_post_requires_csrf_and_page_button_works(self):
        self.assertEqual(self.client.post(self.url).status_code, 403)
        page = self.client.get(reverse('confirm'))
        self.assertContains(page, f'action="{self.url}"')
        self.client.post(self.url, {'csrfmiddlewaretoken': page.context['csrf_token']})
        self.assertTrue(User.objects.filter(username='NEW1234', is_active=True).exists())


class PhoneLockoutTests(TestCase):
    def test_other_spelling_of_phone_does_not_reset_the_counter(self):
        user = User.objects.create_user('LOCKED', password='right')
        UserProfile.objects.create(user=user, phone='+77001234567')
        spellings = ['+77001234567', '7 700 123 45 67', '7(700)123-45-67', '77001234567']
        for i in range(10):
            self.client.post(reverse('login'), {'phone': spellings[i % 4], 'password': 'no'})
        self.client.post(reverse('login'), {'phone': '7-700-123-4567', 'password': 'right'})
        self.assertNotIn('_auth_user_id', self.client.session)
