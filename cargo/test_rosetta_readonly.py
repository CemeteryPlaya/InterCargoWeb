import subprocess
import sys
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

RU = ('Редактирование переводов на этом сервере отключено: '
      'переводы правятся локально и выкатываются через git.')
EN = ('Editing translations is disabled on this server: '
      'translations are edited locally and shipped via git.')
KK = ('Бұл серверде аудармаларды өңдеу өшірілген: '
      'аудармалар жергілікті түрде түзетіліп, git арқылы жеткізіледі.')


class RosettaReadOnlyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_superuser(
            'root_ro', 'root_ro@example.com', 'pw-12345-xyz')

    def setUp(self):
        self.client.force_login(self.user)
        self.form_url = reverse(
            'rosetta-form',
            kwargs={'po_filter': 'project', 'lang_id': 'kk', 'idx': 0})

    @override_settings(ROSETTA_WRITE_ENABLED=False)
    def test_post_forbidden_when_disabled(self):
        r = self.client.post(self.form_url, {})
        self.assertEqual(r.status_code, 403)
        self.assertIn(RU, r.content.decode())

    @override_settings(ROSETTA_WRITE_ENABLED=False)
    def test_post_forbidden_message_translated(self):
        r = self.client.post(self.form_url, {}, HTTP_ACCEPT_LANGUAGE='en')
        self.assertEqual(r.status_code, 403)
        self.assertIn(EN, r.content.decode())
        r = self.client.post(self.form_url, {}, HTTP_ACCEPT_LANGUAGE='kk')
        self.assertIn(KK, r.content.decode())

    @override_settings(ROSETTA_WRITE_ENABLED=False)
    def test_get_allowed_when_disabled(self):
        r = self.client.get('/rosetta/')
        self.assertNotEqual(r.status_code, 403)

    @override_settings(ROSETTA_WRITE_ENABLED=True)
    def test_post_allowed_when_enabled(self):
        r = self.client.post(self.form_url, {})
        self.assertNotIn(RU, r.content.decode())

    @override_settings(ROSETTA_WRITE_ENABLED=False)
    def test_non_rosetta_post_untouched(self):
        r = self.client.post('/i18n/setlang/', {'language': 'ru'})
        self.assertNotEqual(r.status_code, 403)

    def test_default_is_false(self):
        self.assertIs(settings.ROSETTA_WRITE_ENABLED, False)
        root = Path(__file__).resolve().parent.parent
        out = subprocess.run(
            [sys.executable, '-c',
             'import cargo.settings_dev as s; print(s.ROSETTA_WRITE_ENABLED)'],
            cwd=root, capture_output=True, text=True, check=True)
        self.assertEqual(out.stdout.strip().splitlines()[-1], 'True')
