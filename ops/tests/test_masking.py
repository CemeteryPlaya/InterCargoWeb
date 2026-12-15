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


class FixRound3Tests(SimpleTestCase):
    def test_phones_in_text(self):
        for raw in ('+7 706 644 06 25', '87066440625', '+7(706)644-06-25', '7 706 644 06 25'):
            self.assertEqual(scrub_secrets(f'call {raw} now', {}), 'call +7 706 *** ** 25 now', raw)

    def test_phone_negatives(self):
        for text in ('id 123456789012', 'n 12345678', '2026-12-15 11:40:00', 'sum 870664406259',
                     'x 2026-12-18 11:40:00'):
            self.assertEqual(scrub_secrets(text, {}), text, text)

    def test_email_in_text(self):
        self.assertEqual(scrub_secrets('user sunrise@gmail.com failed', {}), 'user s***@gmail.com failed')
        self.assertEqual(scrub_secrets('a @ b', {}), 'a @ b')

    def test_ipv4_in_text(self):
        self.assertEqual(scrub_secrets('from 185.12.34.56 ok', {}), 'from 185.12.*.* ok')
        self.assertEqual(scrub_secrets('185.12.34.56:8080', {}), '185.12.*.*:8080')
        self.assertEqual(scrub_secrets('127.0.0.1 and 0.0.0.0', {}), '127.0.0.1 and 0.0.0.0')
        self.assertEqual(scrub_secrets('v 999.1.1.1', {}), 'v 999.1.1.1')

    def test_params(self):
        out = scrub_secrets('GET /p?id=5&access_token=abc123&sessionid=zz9&sig=Q1 HTTP', {})
        for leak in ('abc123', 'zz9', 'Q1'):
            self.assertNotIn(leak, out)
        self.assertIn('id=5', out)
        self.assertIn('access_token=***', out)
        self.assertNotIn('xyz', scrub_secrets("form code=xyz'", {}))
        self.assertEqual(scrub_secrets('page=2&sort=asc', {}), 'page=2&sort=asc')

    def test_unclosed_quote_fail_closed(self):
        out = scrub_secrets('{"password": "' + 'a' * 600 + ' tail\nnext line', {})
        self.assertNotIn('aaaa', out)
        self.assertNotIn('tail', out)
        self.assertIn('next line', out)
        self.assertEqual(scrub_secrets('{"password": "x"} ok', {}), '{"password": "***"} ok')

    def test_acronym_key(self):
        self.assertEqual(mask_arguments({'IPAddress': '185.12.34.56'})['IPAddress'], '185.12.*.*')
        self.assertEqual(mask_arguments({'userIPAddress': '185.12.34.56'})['userIPAddress'], '185.12.*.*')

    def test_timing(self):
        import time
        for text in ('1 ' * 100_000, '7' * 200_000, ('87 ' * 70_000), 'a.' * 100_000,
                     ('a@' * 50_000), '1.' * 100_000, 'key=' * 50_000):
            t = time.perf_counter()
            scrub_secrets(text, {})
            self.assertLess(time.perf_counter() - t, 0.5, text[:8])


class FixRound4Tests(SimpleTestCase):
    def test_phone_positive(self):
        for raw in ('+7 706 644 06 25', '87066440625', '+7(706)644-06-25', '%2B77066440625'):
            self.assertEqual(scrub_secrets(f'tel {raw}.', {}), 'tel +7 706 *** ** 25.', raw)

    def test_phone_negative(self):
        for text in ('78123456789', 'ids 8 12 34 56 78 90', 'amount=87066440625.50'):
            self.assertEqual(scrub_secrets(text, {}), text, text)

    def test_params_kept(self):
        for text in ('track_code=ABC1', 'status_code=500', 'Response(status_code=500)', 'qr_code=Q',
                     'promo_code=P', 'design=x', 'keyword=k', 'hotkey=h'):
            self.assertEqual(scrub_secrets(text, {}), text, text)

    def test_params_redacted(self):
        for name in ('csrfmiddlewaretoken', 'access_token', 'api_key', 'apiKey', 'sessionid',
                     'code', 'sig', 'key', 'otp', 'x' * 39 + '_token'):
            out = scrub_secrets(f'a=1&{name}=LEAKVAL9&b=2', {})
            self.assertNotIn('LEAKVAL9', out, name)
            self.assertIn('b=2', out)
        self.assertEqual(len('x' * 39 + '_token'), 45)

    def test_ip_version_strings(self):
        self.assertEqual(scrub_secrets('Python 3.12.1.0 on', {}), 'Python 3.12.1.0 on')
        self.assertEqual(scrub_secrets('v 1.2.3.4', {}), 'v 1.2.3.4')
        self.assertEqual(scrub_secrets('1.2.3.4.5', {}), '1.2.3.4.5')
        self.assertEqual(scrub_secrets('from 185.12.34.56', {}), 'from 185.12.*.*')

    def test_key_acronyms(self):
        for key in ('clientIPs', 'allowedIPs', 'IPAddress'):
            self.assertEqual(mask_arguments({key: '185.12.34.56'})[key], '185.12.*.*', key)
        keep = {'receipt_number': 'a', 'description': 'b', 'shipment': 'c', 'zip': 'd', 'tips': 'e'}
        self.assertEqual(mask_arguments(keep), keep)
        self.assertEqual(mask_arguments({'csrfmiddlewaretoken': 'x'})['csrfmiddlewaretoken'], '***')

    def test_timing_big_quoted(self):
        import time
        for text in ('password="' * 20_000, 'a=' * 100_000, 'a_' * 100_000, 'x' * 200_000 + '=1'):
            t = time.perf_counter()
            scrub_secrets(text, {})
            self.assertLess(time.perf_counter() - t, 0.5, text[:8])


class FixRound5Tests(SimpleTestCase):
    def test_safe_params_kept(self):
        from ops.masking import SAFE_PARAMS
        for name in SAFE_PARAMS:
            text = f'x {name}=VAL1 y'
            self.assertEqual(scrub_secrets(text, {}), text, name)
        self.assertEqual(scrub_secrets('Response(status_code=500)', {}), 'Response(status_code=500)')

    def test_params_redacted(self):
        for name in ('csrfmiddlewaretoken', 'access_token', 'api_key', 'apiKey', 'key', 'private_key',
                     'sessionid', 'code', 'auth_code', 'sig', 'signature', 'pin', 'otp', 'password',
                     'pass', 'pwd', '_token', '-secret', 'x' * 39 + '_token'):
            out = scrub_secrets(f'a=1&{name}=LEAKVAL9&b=2', {})
            self.assertNotIn('LEAKVAL9', out, name)
            self.assertIn('b=2', out, name)
        self.assertEqual(scrub_secrets('f(token=abc)', {}), 'f(token=***)')

    def test_phones(self):
        for raw in ('+7 906 123 45 67', '+79061234567', '8 (906) 123-45-67', '87066440625',
                    '77066440625', '%2B77066440625'):
            out = scrub_secrets(f'tel {raw} end', {})
            self.assertIn('***', out, raw)
            self.assertNotIn('123', out.replace('***', ''), raw)
        for text in ('78123456789', '89123456789', 'amount=87066440625.50', 'amount=87066440625',
                     'ids 8 12 34 56 78 90', '12345678901', 'ab87066440625'):
            self.assertEqual(scrub_secrets(text, {}), text, text)

    def test_ipv4(self):
        for text in ('Python 3.12.1.0', 'v1.2.3.4', 'build 10.0.19041.1'):
            self.assertEqual(scrub_secrets(text, {}), text, text)
        self.assertEqual(scrub_secrets('client 185.12.34.56', {}), 'client 185.12.*.*')
        self.assertEqual(scrub_secrets('serv 10.1.2.3', {}), 'serv 10.1.*.*')
        self.assertEqual(scrub_secrets('ip=185.12.34.56', {}), 'ip=185.12.*.*')


class FixRound6Tests(SimpleTestCase):
    def test_short_words_whole_piece(self):
        for name in ('shipping_method', 'consignee', 'barcode', 'postal_code', 'region_code', 'pvz_code',
                     'credit', 'author', 'otpravitel', 'mapping', 'unicode', 'shipping_status'):
            text = f'{name}=VAL1'
            self.assertEqual(scrub_secrets(text, {}), text, name)
        for name in ('pin', 'user_pin', 'sig', 'otp_code', 'auth', 'auth_token', 'apiKey', 'key',
                     'private_key', 'pickup_code', 'shipping_token'):
            self.assertNotIn('VAL1', scrub_secrets(f'{name}=VAL1', {}), name)

    def test_money_context(self):
        self.assertEqual(scrub_secrets('amount=87066440625.50', {}), 'amount=87066440625.50')
        self.assertEqual(scrub_secrets('total_price=87066440625', {}), 'total_price=87066440625')
        self.assertEqual(scrub_secrets('consumption=+7 706 644 06 25', {}), 'consumption=+7 706 *** ** 25')
        self.assertEqual(scrub_secrets('amount=+7 706 644 06 25', {}), 'amount=+7 706 *** ** 25')
        self.assertEqual(scrub_secrets('amount=8 706 644 06 25', {}), 'amount=+7 706 *** ** 25')
        self.assertEqual(scrub_secrets('phone_sum=87066440625', {}), 'phone_sum=+7 706 *** ** 25')

    def test_value_delimiters(self):
        self.assertEqual(scrub_secrets('a=1,token=X1Y', {}), 'a=1,token=***')
        self.assertEqual(scrub_secrets('lang=ru;sessionid=X1Y', {}), 'lang=ru;sessionid=***')

    def test_long_name(self):
        self.assertNotIn('LEAK', scrub_secrets('x' * 120 + '_token=LEAK', {}))
        import time
        t = time.perf_counter()
        scrub_secrets('x' * 200_000 + '=1', {})
        scrub_secrets('a-' * 100_000 + 'b=1', {})
        self.assertLess(time.perf_counter() - t, 0.5)


class PushHookFollowUpTests(SimpleTestCase):
    """Ключи на key/cred/auth и значения с «,»/«;» (замечания проверки безопасности при пуше)."""

    def test_key_cred_auth_names_redacted(self):
        for name in ('xapikey', 'publickeys', 'shipping_key', 'credentials', 'usercreds',
                     'authorization', 'authtoken'):
            with self.subTest(name=name):
                self.assertNotIn('LEAK', scrub_secrets(f'{name}=LEAK', {}))

    def test_safe_names_still_visible(self):
        for name in ('keyword', 'hotkey', 'author', 'credit', 'shipping_method', 'track_code'):
            with self.subTest(name=name):
                self.assertIn('VISIBLE', scrub_secrets(f'{name}=VISIBLE', {}))

    def test_secret_value_with_comma_fully_masked(self):
        out = scrub_secrets('password=abc,def;ghi rest', {})
        self.assertNotIn('def', out)
        self.assertNotIn('ghi', out)
        self.assertIn('rest', out)

    def test_pairs_after_separator_handled(self):
        out = scrub_secrets('a=1,token=X1;lang=ru;sessionid=X2 password=abc,token=X3', {})
        for leak in ('X1', 'X2', 'X3', 'abc'):
            self.assertNotIn(leak, out)
        self.assertIn('a=1', out)
        self.assertIn('lang=ru', out)

    def test_status_code_paren_kept(self):
        self.assertEqual(scrub_secrets('Response(status_code=500)', {}), 'Response(status_code=500)')

    def test_many_pairs_linear(self):
        import time
        text = ','.join(f'k{i}=v{i}' for i in range(20000))
        t0 = time.perf_counter()
        scrub_secrets(text, {})
        self.assertLess(time.perf_counter() - t0, 0.5)

    def test_embedded_pairs_inside_plain_values(self):
        for text in ('a=x(token=S1)', 'a=x;b,token=S1', 'a=x/sessionid=S1',
                     'a=b(c=d(api_key=S1))', 'next=/login?password=S1'):
            with self.subTest(text=text):
                self.assertNotIn('S1', scrub_secrets(text, {}))
        self.assertEqual(scrub_secrets('a=x(lang=ru)', {}), 'a=x(lang=ru)')
