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


class FixRound1Tests(SimpleTestCase):
    def test_key_segments(self):
        out = mask_arguments({'receipt_number': 'A1', 'description': 'd', 'shipment': 's',
                              'payer_ip': '185.12.34.56', 'phone_number': '+77066440625'})
        self.assertEqual(out['receipt_number'], 'A1')
        self.assertEqual(out['description'], 'd')
        self.assertEqual(out['shipment'], 's')
        self.assertEqual(out['payer_ip'], '185.12.*.*')
        self.assertEqual(out['phone_number'], '+7 706 *** ** 25')

    def test_non_string_sensitive(self):
        self.assertEqual(mask_arguments({'phone': 77066440625})['phone'], '+7 706 *** ** 25')
        self.assertEqual(mask_arguments({'password': 12345678})['password'], '***')
        self.assertEqual(mask_arguments({'token': {'a': 1}})['token'], '***')
        self.assertEqual(mask_arguments({'email': ['a@b.c']})['email'], '***')

    def test_longest_first(self):
        env = {'A_KEY': 'abcdefgh', 'B_TOKEN': 'abcdefgh12345678'}
        self.assertNotIn('12345678', scrub_secrets('x abcdefgh12345678 y', env))

    def test_bearer_and_quoted(self):
        self.assertEqual(scrub_secrets('got Bearer abc.def-123', {}), 'got Bearer ***')
        out = scrub_secrets("{'HTTP_AUTHORIZATION': 'Bearer sekret99'}", {})
        self.assertNotIn('sekret99', out)
        self.assertNotIn('hunter22', scrub_secrets('{"password": "hunter22"}', {}))
        self.assertNotIn('hunter22', scrub_secrets("password = 'hunter22'", {}))
        self.assertNotIn('tok123', scrub_secrets("'authorization': 'tok123'", {}))
        self.assertNotIn('tok123', scrub_secrets('authorization="tok123"', {}))

    def test_ip_port_and_garbage(self):
        self.assertEqual(mask_ip('185.12.34.56:8080'), '185.12.*.*')
        self.assertEqual(mask_ip('garbage'), '***')


class FixRound2Tests(SimpleTestCase):
    def _fast(self, fn):
        import time
        t = time.perf_counter()
        fn()
        self.assertLess(time.perf_counter() - t, 0.5)

    def test_no_quadratic_backtracking(self):
        self._fast(lambda: scrub_secrets('a' * 100_000, {}))
        self._fast(lambda: scrub_secrets(('x' * 50 + ' ') * 4000, {}))
        self._fast(lambda: scrub_secrets('password="' * 5000, {}))
        self._fast(lambda: scrub_secrets('Bearer ' + ' ' * 50_000, {}))
        self._fast(lambda: mask_arguments({'q': 'a' * 100_000}))

    def test_quoted_still_works(self):
        self.assertNotIn('tok123', scrub_secrets("{'HTTP_AUTHORIZATION': 'tok123'}", {}))

    def test_key_camel_hyphen_plural(self):
        out = mask_arguments({'phoneNumber': '+77066440625', 'phones': '+77066440625',
                              'user_emails': 'sunrise@gmail.com', 'payer-ip': '185.12.34.56',
                              'apiToken': 'abc'})
        self.assertEqual(out['phoneNumber'], '+7 706 *** ** 25')
        self.assertEqual(out['phones'], '+7 706 *** ** 25')
        self.assertEqual(out['user_emails'], 's***@gmail.com')
        self.assertEqual(out['payer-ip'], '185.12.*.*')
        self.assertEqual(out['apiToken'], '***')
        keep = {'receipt_number': 'a', 'description': 'b', 'shipment': 'c', 'zip': 'd'}
        self.assertEqual(mask_arguments(keep), keep)
