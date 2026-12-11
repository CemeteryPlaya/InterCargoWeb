"""Диагностика подключения к Freedom Pay: настройки, доступность API и создание
тестовых платежей с разным набором параметров — чтобы найти параметр, на котором
падает API. Перебирает FREEDOM_API_URL и api.freedompay.kz, адреса Merchant API
init_payment и init_payment.php (то, чем пользуется сайт), для сравнения — Gateway
/g2g/payment_page (без PCI DSS отвечает HTTP 500), с pg_testing_mode=1 и без.
Создаются только ссылки на платёжную страницу на 25 ₸ — карту никто не вводит,
деньги не списываются.
Значения секретов не печатаются.

    python manage.py freedom_diagnose
    python manage.py freedom_diagnose --site-url https://xxxx.ngrok-free.app
"""
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from django.conf import settings
from django.core.management.base import BaseCommand

from payments import freedom
from payments.services import HTTP_TIMEOUT, user_agent

PROD_API = 'https://api.freedompay.kz'


def _post(url, data):
    """(HTTP-код, тело) без исключений на 4xx/5xx."""
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode('utf-8'), method='POST', headers={
        'Content-Type': 'application/x-www-form-urlencoded',
        'Accept': 'application/xml',
        'User-Agent': user_agent(),
    })
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            return resp.status, resp.read().decode('utf-8', 'replace')
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode('utf-8', 'replace')
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return None, str(exc)


def _summary(code, body):
    try:
        root = ET.fromstring(body)
        fields = {child.tag: (child.text or '').strip() for child in root if len(child) == 0}
        parts = [f"pg_status={fields.get('pg_status')}"]
        if fields.get('pg_error_code'):
            parts.append(f"код={fields['pg_error_code']} «{fields.get('pg_error_description', '')}»")
        if fields.get('pg_redirect_url'):
            parts.append('pg_redirect_url получен')
        return f'HTTP {code}: ' + ', '.join(parts)
    except ET.ParseError:
        title = ''
        if '<title>' in body:
            title = body.split('<title>', 1)[1].split('</title>', 1)[0].strip()
        return f'HTTP {code}: не XML — {title or body[:150].strip()!r}'


class Command(BaseCommand):
    help = 'Проверка подключения к Freedom Pay (тестовые платежи, деньги не списываются).'

    def add_arguments(self, parser):
        parser.add_argument('--site-url', default='', help='Адрес сайта для pg_result_url/pg_success_url '
                            '(по умолчанию EPAY_SITE_URL или http://127.0.0.1:8000).')

    def handle(self, *args, **opts):
        merchant = str(settings.FREEDOM_MERCHANT_ID)
        secret = str(settings.FREEDOM_SECRET_KEY)
        api = settings.FREEDOM_API_URL
        site = (opts['site_url'] or settings.EPAY_SITE_URL or 'http://127.0.0.1:8000').rstrip('/')

        self.stdout.write('== Настройки')
        self.stdout.write(f'FREEDOM_API_URL = {api}')
        self.stdout.write(f'FREEDOM_ENABLED = {settings.FREEDOM_ENABLED}, FREEDOM_TEST_MODE = {settings.FREEDOM_TEST_MODE}')
        self.stdout.write(f'FREEDOM_MERCHANT_ID: длина {len(merchant)}, только цифры: {merchant.isdigit()}')
        self.stdout.write(f'FREEDOM_SECRET_KEY: длина {len(secret)}')
        for name, value in (('FREEDOM_MERCHANT_ID', merchant), ('FREEDOM_SECRET_KEY', secret)):
            if not value:
                self.stdout.write(self.style.ERROR(f'{name} пустой'))
            elif value != value.strip() or value[:1] in '"\'' or value[-1:] in '"\'':
                self.stdout.write(self.style.ERROR(f'{name}: пробелы или кавычки по краям — уберите их в .env'))
        self.stdout.write(f'Адрес сайта для возврата: {site}')
        if not merchant or not secret:
            return

        hosts = [api] + ([PROD_API] if api != PROD_API else [])
        seq = [0]

        def order_id():
            seq[0] += 1
            return f'{int(time.time()) % 10**8:08d}{seq[0]:04d}'

        def call(host, path, script, params):
            data = {k: str(v) for k, v in params.items()}
            data['pg_merchant_id'] = merchant
            data['pg_order_id'] = order_id()
            data['pg_salt'] = secrets.token_hex(8)
            data['pg_sig'] = freedom.sign(script, data)
            text = _summary(*_post(f'{host}/{path}', data))
            time.sleep(2)  # документация: пауза 1,5–2 с между платёжными запросами
            return 'pg_redirect_url получен' in text, text

        minimal = {'pg_amount': '25', 'pg_currency': 'KZT', 'pg_description': 'Inter Cargo test'}
        endpoints = [(freedom.INIT_SCRIPT, freedom.INIT_SCRIPT), ('init_payment.php', 'init_payment.php'),
                     ('g2g/payment_page', 'payment_page')]
        working = None
        for host in hosts:
            self.stdout.write(f'\n== {host}')
            req = urllib.request.Request(f'{host}/status/healthcheck', headers={'User-Agent': user_agent()})
            try:
                with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                    self.stdout.write(f'healthcheck: HTTP {resp.status}')
            except urllib.error.HTTPError as exc:
                self.stdout.write(f'healthcheck: HTTP {exc.code}')
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                self.stdout.write(f'healthcheck: нет соединения — {exc}')
                continue
            for path, script in endpoints:
                for testing in (True, False):
                    params = dict(minimal, pg_testing_mode='1') if testing else dict(minimal)
                    ok, text = call(host, path, script, params)
                    label = 'с pg_testing_mode=1' if testing else 'без pg_testing_mode'
                    self.stdout.write(f'{path}, {label}: {text}')
                    if ok and working is None:
                        working = (host, path, script, testing)

        if working is None:
            self.stdout.write(self.style.ERROR(
                '\nНи одна комбинация не создала платёж — нужна помощь менеджера Freedom Pay.'))
            return
        host, path, script, testing = working
        self.stdout.write(self.style.SUCCESS(
            f'\nРаботает: {host}/{path}' + (' с pg_testing_mode=1' if testing else ' без pg_testing_mode')))
        self.stdout.write('== Параметры сайта добавляются по группам')
        groups = [
            ('ссылки возврата и колбэка', {
                'pg_result_url': f'{site}/payments/freedom/result', 'pg_request_method': 'POST',
                'pg_success_url': f'{site}/payments/epay/return/1/', 'pg_success_url_method': 'GET',
                'pg_failure_url': f'{site}/payments/epay/return/1/?failed=1', 'pg_failure_url_method': 'GET'}),
            ('язык, срок жизни, pg_param1, одностадийная схема', {'pg_language': 'ru', 'pg_lifetime': '3600',
                                                               'pg_param1': 'IC-000001', 'pg_auto_clearing': '1'}),
            ('описание кириллицей', {'pg_description': 'Inter Cargo: оплата доставки, чек IC-000001'}),
            ('данные клиента (id, email, телефон)', {'pg_user_id': '1', 'pg_user_contact_email': 'test@example.com',
                                                     'pg_user_phone': '77777777777'}),
            ('IP клиента 127.0.0.1', {'pg_user_ip': '127.0.0.1'}),
        ]
        params = dict(minimal, pg_testing_mode='1') if testing else dict(minimal)
        for title, extra in groups:
            params.update(extra)
            _, text = call(host, path, script, params)
            self.stdout.write(f'+ {title}: {text}')
