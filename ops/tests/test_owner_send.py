import json
from unittest import mock

from django.test import SimpleTestCase, override_settings

from ops import alerts


class FakeResp:
    def __init__(self, body):
        self.body = body

    def read(self):
        return json.dumps(self.body).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@override_settings(TELEGRAM_BOT_TOKEN='123:FAKE')
class BotApiTests(SimpleTestCase):
    def test_returns_message_id_and_sends_markup(self):
        seen = {}

        def fake(req, timeout=0):
            seen['url'] = req.full_url
            seen['data'] = req.data.decode()
            return FakeResp({'ok': True, 'result': {'message_id': 77}})

        with mock.patch('urllib.request.urlopen', fake):
            res = alerts._bot_api_send(5, 'hi', reply_markup={'inline_keyboard': []})
        self.assertEqual(res, 77)
        self.assertIn('/sendMessage', seen['url'])
        self.assertIn('reply_markup', seen['data'])

    def test_edit_method(self):
        seen = {}

        def fake(req, timeout=0):
            seen['url'] = req.full_url
            seen['data'] = req.data.decode()
            return FakeResp({'ok': True, 'result': {'message_id': 9}})

        with mock.patch('urllib.request.urlopen', fake):
            alerts._bot_api_send(5, 'x', method='editMessageText', message_id=9)
        self.assertIn('/editMessageText', seen['url'])
        self.assertIn('message_id=9', seen['data'])

    def test_failure_is_falsy(self):
        with mock.patch('urllib.request.urlopen', side_effect=OSError('x')):
            self.assertFalse(alerts._bot_api_send(5, 'x'))
        with mock.patch('urllib.request.urlopen', lambda *a, **k: FakeResp({'ok': False})):
            self.assertFalse(alerts._bot_api_send(5, 'x'))

    def test_no_token(self):
        with override_settings(TELEGRAM_BOT_TOKEN=''):
            self.assertFalse(alerts._bot_api_send(5, 'x'))


@override_settings(OPS_ALERT_CHAT_IDS='111,222,111')
class SendOwnerTests(SimpleTestCase):
    def test_send_owner_dedup_and_only_delivered(self):
        calls = []

        def fake(chat_id, text, **kw):
            calls.append(chat_id)
            return 5 if chat_id == 111 else None

        with mock.patch.object(alerts, 'recipients', return_value=[]), \
                mock.patch.object(alerts, '_bot_api_send', side_effect=fake):
            res = alerts.send_owner('t')
        self.assertEqual(res, [[111, 5]])
        self.assertEqual(calls, [111, 222])

    def test_send_owner_no_rate_limit(self):
        with mock.patch.object(alerts, 'recipients', return_value=[]), \
                mock.patch.object(alerts, '_bot_api_send', return_value=3):
            for _ in range(alerts.MAX_ALERTS_PER_HOUR + 5):
                self.assertTrue(alerts.send_owner('t'))

    def test_edit_owner_messages(self):
        with mock.patch.object(alerts, '_bot_api_send', side_effect=[True, False]) as m:
            n = alerts.edit_owner_messages([[1, 2], [3, 4]], 'new')
        self.assertEqual(n, 1)
        self.assertEqual(m.call_args_list[0].kwargs['method'], 'editMessageText')
        self.assertEqual(m.call_args_list[0].kwargs['message_id'], 2)
