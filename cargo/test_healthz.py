import tempfile
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.db import OperationalError
from django.test import Client, TestCase, override_settings

from analytics.models import PageView
from cargo import healthz as healthz_module


class HealthzTests(TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.rev_file = self.base / 'REVISION'
        self.rev_file.write_text('a' * 40, encoding='utf-8')
        override = override_settings(BASE_DIR=self.base)
        override.enable()
        self.addCleanup(override.disable)
        healthz_module._reset_revision_cache()
        self.addCleanup(healthz_module._reset_revision_cache)

    def test_ok_fields(self):
        response = self.client.get('/healthz/')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(set(data), {'status', 'version', 'revision'})
        self.assertEqual(data['status'], 'ok')
        self.assertEqual(data['version'], settings.APP_VERSION)
        self.assertEqual(data['revision'], 'a' * 40)

    def test_revision_fixed_on_first_request(self):
        self.assertEqual(self.client.get('/healthz/').json()['revision'], 'a' * 40)
        self.rev_file.write_text('b' * 40, encoding='utf-8')
        self.assertEqual(self.client.get('/healthz/').json()['revision'], 'a' * 40)

    def test_missing_revision_file(self):
        self.rev_file.unlink()
        self.assertEqual(self.client.get('/healthz/').json()['revision'], 'unknown')

    def test_db_error_503_without_details(self):
        with mock.patch('cargo.healthz.connection.cursor',
                        side_effect=OperationalError('secret detail')):
            response = self.client.get('/healthz/')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {'status': 'error'})
        self.assertNotIn(b'secret', response.content)

    def test_anonymous_allowed(self):
        response = Client().get('/healthz/')
        self.assertEqual(response.status_code, 200)

    def test_no_pageview(self):
        self.client.get('/healthz/', HTTP_ACCEPT='text/html')
        self.assertEqual(PageView.objects.count(), 0)

    def test_no_store(self):
        response = self.client.get('/healthz/')
        self.assertIn('no-store', response['Cache-Control'])

    def test_post_405(self):
        self.assertEqual(self.client.post('/healthz/').status_code, 405)
