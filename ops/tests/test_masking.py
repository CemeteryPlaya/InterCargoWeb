from django.test import SimpleTestCase

from ops.masking import mask_arguments, mask_email, mask_ip, mask_phone, scrub_secrets


class MaskingTests(SimpleTestCase):
    def test_phone(self):
        self.assertEqual(mask_phone('+77066440625'), '+7 706 *** ** 25')
        self.assertEqual(mask_phone('87066440625'), '+7 706 *** ** 25')
        self.assertEqual(mask_phone(''), '')
        self.assertEqual(mask_phone('abc'), '***')

    def test_email(self):
        self.assertEqual(mask_email('sunrise@gmail.com'), 's***@gmail.com')
        self.assertEqual(mask_email('nodomain'), '***')

    def test_ip(self):
        self.assertEqual(mask_ip('185.12.34.56'), '185.12.*.*')
        self.assertEqual(mask_ip('2a03:1b20:3:f011::a1'), '2a03:1b20:*')
        self.assertEqual(mask_ip(None), '')

    def test_scrub_secrets(self):
        env = {'TELEGRAM_BOT_TOKEN': 'abcdefgh123', 'SHORT_KEY': 'abc', 'SITE_URL': 'https://cargointer.kz'}
        out = scrub_secrets('token=abcdefgh123 x', env)
        self.assertNotIn('abcdefgh123', out)
        self.assertEqual(scrub_secrets('abc here', env), 'abc here')
        self.assertEqual(scrub_secrets('Authorization: Bearer xyz', {}), 'Authorization: ***')
        self.assertEqual(scrub_secrets('password=hunter22', {}), 'password=***')
        self.assertIn('https://cargointer.kz', scrub_secrets('see https://cargointer.kz', env))

    def test_scrub_uses_os_environ_by_default(self):
        import os
        from unittest import mock
        with mock.patch.dict(os.environ, {'MY_SECRET_X': 'zzzzzzzz99'}):
            self.assertNotIn('zzzzzzzz99', scrub_secrets('v=zzzzzzzz99'))

    def test_mask_arguments(self):
        out = mask_arguments({'phone': '+77066440625', 'q': 'x', 'nested': [{'email': 'sunrise@gmail.com',
                              'password': 'p', 'ip': '185.12.34.56'}], 'n': 5})
        self.assertEqual(out['phone'], '+7 706 *** ** 25')
        self.assertEqual(out['q'], 'x')
        self.assertEqual(out['nested'][0], {'email': 's***@gmail.com', 'password': '***', 'ip': '185.12.*.*'})
        self.assertEqual(out['n'], 5)
        self.assertEqual(mask_arguments('Authorization: abc'), 'Authorization: ***')
