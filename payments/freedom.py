"""Интеграция с Freedom Pay — интернет-эквайринг группы Freedom
(Merchant API, https://docs.freedompay.kz/overview-741636m0).

Merchant API, а не Gateway API (/g2g/*): карту клиент вводит на странице
Freedom Pay, PCI DSS не нужен. Gateway API требует PCI DSS — для магазина без
него /g2g/payment_page отвечает HTTP 500 (проверено 2026-11-30, менеджер Freedom
указал метод init_payment).

Поток оплаты чека:
1. `services.create_payment(provider='freedom')` — строка EpayPayment;
   invoice_id уходит в Freedom Pay как pg_order_id.
2. `init_payment` — POST /init_payment, в ответ pg_redirect_url: клиента
   отправляем на платёжную страницу Freedom Pay (данные карты вводятся там).
   Схема всегда одностадийная (pg_auto_clearing=1): деньги списываются сразу.
3. После оплаты Freedom Pay шлёт server-to-server запрос на pg_result_url
   (`handle_result`) и возвращает клиента на pg_success_url / pg_failure_url.
   Браузерному возврату не доверяем: только подписанный колбэк или
   /get_status3.php (`sync_payment`) отмечают чек оплаченным.
4. Подпись pg_sig: MD5 от «имя_скрипта;значения параметров, отсортированных по
   имени;secret_key» (имя скрипта — часть URL после последнего «/», как в
   запросе: init_payment, get_status3.php). Колбэк без
   верной подписи не принимается; подпись ответов API тоже проверяется. Потерянные колбэки добирает
   `services.sync_pending_payments` (Freedom Pay повторяет колбэк через 15 минут,
   затем дважды каждые 30 минут; сверка — страховка сверху).

HTTP — через urllib (без новых зависимостей), ответы API — XML.
"""
import hashlib
import hmac
import logging
import secrets
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from decimal import Decimal, InvalidOperation
from xml.sax.saxutils import escape

from django.conf import settings
from django.db.models import Case, F, Value, When

from .models import EpayPayment
from .providers import FREEDOM
from .services import (EpayError, HTTP_TIMEOUT, _amount_str, _set_refunded, _truncate_bytes, mark_failed,
                       mark_paid, user_agent)

logger = logging.getLogger(__name__)

# Скрипты Merchant API (имя скрипта = последняя часть пути, входит в подпись).
INIT_SCRIPT = 'init_payment'
STATUS_SCRIPT = 'get_status3.php'
# pg_payment_status из get_status3.php: new, waiting, process, success, error.
# Отменённый или возвращённый платёж остаётся «success» — возврат видно по
# pg_refund_amount / pg_revoked_amount (отрицательные суммы).
PAID_STATUSES = {'success'}
FAILED_STATUSES = {'error'}
# Код ошибки API «платёж не найден» (клиент не дошёл до оплаты).
NOT_FOUND_CODES = {'11068'}
# pg_language платёжной страницы.
LANGUAGES = {'ru': 'ru', 'kk': 'kz', 'en': 'en'}
DESCRIPTION_MAX_BYTES = 250
# Сколько живёт ссылка на оплату (сек). Совпадает с services.ABANDONED_AFTER.
PAYMENT_LIFETIME = 3600
# Причина «Требует внимания» при частичном возврате денег банком.
PARTIAL_REFUND_NOTE = 'Частичный возврат через банк — разобрать вручную'
PARTIAL_REFUND_STATUS = 'partial_refund'


# ── Подпись ──────────────────────────────────────────

def sign(script, params, secret=None):
    """pg_sig для набора параметров. pg_sig в params игнорируется."""
    secret = settings.FREEDOM_SECRET_KEY if secret is None else secret
    values = [str(params[key]) for key in sorted(params) if key != 'pg_sig']
    raw = ';'.join([script, *values, secret])
    return hashlib.md5(raw.encode('utf-8')).hexdigest()


def verify(script, params):
    received = str(params.get('pg_sig') or '')
    return bool(received) and hmac.compare_digest(sign(script, params), received)


def script_name(path):
    """Имя скрипта для подписи колбэка: часть пути после последнего «/»."""
    return path.split('?', 1)[0].rsplit('/', 1)[-1]


# ── HTTP ─────────────────────────────────────────────

def _http_post(url, data):
    payload = urllib.parse.urlencode(data).encode('utf-8')
    req = urllib.request.Request(url, data=payload, method='POST', headers={
        'Content-Type': 'application/x-www-form-urlencoded',
        'Accept': 'application/xml',
        'User-Agent': user_agent(),
    })
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            return resp.read().decode('utf-8')
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode('utf-8', 'replace')
        if '<title>' in detail:  # HTML-страница ошибки — в лог только заголовок
            detail = detail.split('<title>', 1)[1].split('</title>', 1)[0].strip()
        raise EpayError(f'Freedom Pay HTTP {exc.code}: {detail[:500]}') from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise EpayError(f'Freedom Pay недоступен: {exc}') from exc


def parse_xml(body):
    """Плоский словарь из <response>: только листовые теги верхнего уровня.

    Разбираются только ответы API Freedom Pay по HTTPS (не ввод клиента);
    expat в Python 3.14 не подгружает внешние сущности и ограничивает их
    раскрытие, поэтому defusedxml не нужен."""
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        raise EpayError(f'Freedom Pay вернул не XML: {body[:200]}') from exc
    return {child.tag: (child.text or '').strip() for child in root if len(child) == 0}


def _is_flat(body):
    try:
        return all(len(child) == 0 for child in ET.fromstring(body))
    except ET.ParseError:
        return False


def _call(script, params):
    """Подписанный запрос к Merchant API (POST {API}/<script>).
    Возвращает разобранный XML-ответ; подпись успешного ответа проверяется."""
    data = {k: str(v) for k, v in params.items()}
    data['pg_merchant_id'] = str(settings.FREEDOM_MERCHANT_ID)
    data['pg_salt'] = secrets.token_hex(8)
    data['pg_sig'] = sign(script, data)
    body = _http_post(f'{settings.FREEDOM_API_URL}/{script}', data)
    answer = parse_xml(body)
    # Ответы с ошибкой Freedom Pay не подписывает. Ответ с вложенными списками
    # (возвраты в get_status3.php) подписан по развёрнутым именам — его не сверяем:
    # канал и так HTTPS до api.freedompay.kz, решение по оплате — по сумме/статусу.
    if answer.get('pg_status') != 'error' and _is_flat(body) and not verify(script, answer):
        raise EpayError(f'Freedom Pay {script}: неверная подпись ответа')
    return answer


# ── Создание оплаты ──────────────────────────────────

def init_payment(payment, *, result_url, success_url, failure_url, language='ru'):
    """Регистрирует платёж в Freedom Pay и возвращает адрес платёжной страницы."""
    user = payment.user
    params = {
        'pg_order_id': payment.invoice_id,
        'pg_amount': _amount_str(payment.amount),
        'pg_currency': payment.currency,
        'pg_description': _truncate_bytes(
            f'Inter Cargo: оплата доставки, чек {payment.receipt_number}', DESCRIPTION_MAX_BYTES),
        'pg_result_url': result_url,
        'pg_request_method': 'POST',
        'pg_success_url': success_url,
        'pg_success_url_method': 'GET',
        'pg_failure_url': failure_url,
        'pg_failure_url_method': 'GET',
        'pg_language': LANGUAGES.get((language or 'ru')[:2], 'ru'),
        'pg_lifetime': PAYMENT_LIFETIME,
        # Одностадийная схема: деньги списываются сразу, без do_capture.
        'pg_auto_clearing': 1,
        # Номер чека возвращается в колбэке и виден в реестрах Freedom Pay.
        'pg_param1': payment.receipt_number,
    }
    if payment.test_mode:
        params['pg_testing_mode'] = 1
    if user:
        params['pg_user_id'] = user.pk
        if user.email:
            params['pg_user_contact_email'] = user.email
        phone = getattr(getattr(user, 'userprofile', None), 'phone', '') or ''
        digits = ''.join(ch for ch in phone if ch.isdigit())
        if digits:
            params['pg_user_phone'] = digits
    if payment.payer_ip:
        params['pg_user_ip'] = payment.payer_ip

    data = _call(INIT_SCRIPT, params)
    if data.get('pg_status') != 'ok' or not data.get('pg_redirect_url'):
        raise EpayError('Freedom Pay отказал в создании платежа: {} {}'.format(
            data.get('pg_error_code', ''), data.get('pg_error_description', '')))
    payment.bank_transaction_id = data.get('pg_payment_id', '')
    payment.save(update_fields=['bank_transaction_id', 'updated_at'])
    return data['pg_redirect_url']


# ── Проверка статуса ─────────────────────────────────

def _to_decimal(value):
    try:
        return Decimal(str(value)).quantize(Decimal('0.01'))
    except (InvalidOperation, TypeError, ValueError):
        return None


def fetch_status(payment):
    """Ответ get_status3.php или None, если Freedom Pay платёж не нашёл
    (клиент не дошёл до оплаты)."""
    # Документация: передавать что-то одно — pg_payment_id или pg_order_id.
    if payment.bank_transaction_id:
        params = {'pg_payment_id': payment.bank_transaction_id}
    else:
        params = {'pg_order_id': payment.invoice_id}
    data = _call(STATUS_SCRIPT, params)
    if data.get('pg_status') == 'error':
        code = data.get('pg_error_code', '')
        if code in NOT_FOUND_CODES:
            logger.info('Freedom Pay status %s: платёж не найден', payment.invoice_id)
            return None
        raise EpayError('Freedom Pay status {}: {} {}'.format(
            payment.invoice_id, code, data.get('pg_error_description', '')))
    # pg_status=pending — платёж ждёт 3-D Secure, pg_payment_status покажет «process».
    if data.get('pg_payment_id') in ('', '0', None):
        return None
    return data


def _refunded(data):
    """Был ли по платежу возврат/отмена: pg_refund_amount (возвраты) или
    pg_revoked_amount (отмена) — ненулевые отрицательные суммы."""
    return _refunded_amount(data) > 0


def _refunded_amount(data):
    """Сколько возвращено/отменено по платежу (положительное число, 0 — ничего):
    сумма модулей pg_refund_amount и pg_revoked_amount."""
    total = Decimal('0')
    for field in ('pg_refund_amount', 'pg_revoked_amount'):
        amount = _to_decimal(data.get(field))
        if amount is not None:
            total += abs(amount)
    return total


def _set_partially_refunded(payment, refunded):
    """Банк вернул часть платежа: оплаты позиций не сторнируются (какой посылке
    принадлежит возврат — неизвестно). Платёж — amount_mismatch, его чеки —
    «Требует внимания», разбор вручную. Повторная сверка ничего не меняет."""
    from django.db import transaction
    from django.utils import timezone
    from myprofile.models import Receipt
    reason = f'Частичный возврат {refunded} из {payment.amount}'
    if (payment.amount_mismatch and payment.bank_status == PARTIAL_REFUND_STATUS
            and payment.reason == reason):
        return
    with transaction.atomic():
        EpayPayment.objects.filter(pk=payment.pk).update(
            amount_mismatch=True, bank_status=PARTIAL_REFUND_STATUS, reason=reason,
            updated_at=timezone.now())
        receipt_ids = set(payment.item_payments.values_list('item__receipt_id', flat=True))
        if payment.receipt_id:
            receipt_ids.add(payment.receipt_id)
        Receipt.objects.filter(pk__in=receipt_ids).update(
            needs_attention=True, attention_reason=PARTIAL_REFUND_NOTE,
            attention_at=timezone.now())
    payment.refresh_from_db()
    logger.error('Freedom Pay %s: частичный возврат %s из %s по чеку %s — разобрать вручную',
                 payment.invoice_id, refunded, payment.amount, payment.receipt_number)


def _only_blocked(data):
    """pg_captured=0 — деньги только заблокированы (двухстадийная схема), не
    списаны. Мы просим pg_auto_clearing=1, но чек отмечаем только по списанию.
    Поле есть только у карточных платежей: его отсутствие — не блокировка."""
    return str(data.get('pg_captured', '')).strip() == '0'


def _tx(data):
    """Поля ответа Freedom Pay → формат, который понимает services.mark_paid."""
    return {
        'statusName': data.get('pg_payment_status') or 'success',
        'id': data.get('pg_payment_id', ''),
        'cardMask': data.get('pg_card_pan', ''),
    }


def sync_payment(payment):
    """Сверяет платёж со статусом в Freedom Pay и применяет результат. Идемпотентно."""
    if payment.status == EpayPayment.STATUS_REFUNDED:
        return payment
    data = fetch_status(payment)
    if not data:
        return payment
    status_name = (data.get('pg_payment_status') or '').lower()
    if payment.status == EpayPayment.STATUS_PAID:
        _apply_paid_refund(payment, data, status_name)
        return payment
    if status_name in PAID_STATUSES and _refunded(data):
        # Деньги списали и уже вернули (отмена) до того, как мы узнали об оплате.
        # Условно в БД: копия могла устареть (sync_pending_payments) — если платёж
        # уже «Оплачен», это возврат оплаченного, его разбирает обычная логика.
        revoked = mark_failed(payment, bank_status='revoked', reason=Case(
            When(reason='', then=Value('revoked')), default=F('reason')))
        if not revoked:
            if payment.status == EpayPayment.STATUS_NEW and payment.item_payments.exists():
                payment = mark_paid(payment, _tx(data))   # оплата уже разложена — долечиваем статус
            if payment.status == EpayPayment.STATUS_PAID:
                _apply_paid_refund(payment, data, status_name)
        return payment
    if status_name in PAID_STATUSES and _only_blocked(data):
        logger.warning('Freedom Pay %s: деньги заблокированы, но не списаны (pg_captured=0) — '
                       'чек не отмечаю', payment.invoice_id)
        payment.bank_status = 'authorized'
        payment.save(update_fields=['bank_status', 'updated_at'])
        return payment
    if status_name in PAID_STATUSES:
        amount = _to_decimal(data.get('pg_amount'))
        if amount != payment.amount:
            logger.error('Freedom Pay %s: сумма %s ≠ сумме заказа %s — не отмечаю оплату',
                         payment.invoice_id, amount, payment.amount)
            payment.bank_status = status_name
            payment.reason = f'Сумма в Freedom Pay {amount} ≠ {payment.amount}'
            payment.save(update_fields=['bank_status', 'reason', 'updated_at'])
            return payment
        return mark_paid(payment, _tx(data))
    if status_name in FAILED_STATUSES:
        # Условно в БД: устаревшая копия «new» не затирает оплату.
        mark_failed(payment, bank_status=status_name)
        return payment
    payment.bank_status = status_name
    payment.save(update_fields=['bank_status', 'updated_at'])
    return payment


def _apply_paid_refund(payment, data, status_name):
    """Возврат по уже оплаченному платежу: полный — сторно раскладки,
    частичный — без сторно, в «Требует внимания»."""
    refunded = _refunded_amount(data)
    if status_name in PAID_STATUSES and refunded > 0:
        if refunded < payment.amount:
            _set_partially_refunded(payment, refunded)
        else:
            _set_refunded(payment, {'statusName': 'refund'})


# ── Колбэк result_url ────────────────────────────────

def handle_result(params, script):
    """Обрабатывает колбэк result_url. Возвращает (pg_status, описание) для ответа.

    pg_result: 1 — оплачен, 0 — отказ, 2 — не завершён. Если оплата нам не
    подходит (сумма/тестовый режим) и Freedom Pay разрешает отказ
    (pg_can_reject=1), отвечаем «rejected» — платёж отменяется и деньги
    возвращаются клиенту автоматически."""
    if not verify(script, params):
        logger.warning('Freedom Pay result: неверная подпись (order %r)', params.get('pg_order_id'))
        return 'error', 'invalid signature'
    order_id = str(params.get('pg_order_id') or '')
    payment = EpayPayment.objects.filter(provider=FREEDOM, invoice_id=order_id).first()
    if payment is None:
        logger.warning('Freedom Pay result: неизвестный pg_order_id %r', order_id)
        return 'error', 'unknown order'

    payment.bank_transaction_id = str(params.get('pg_payment_id') or payment.bank_transaction_id)[:64]
    payment.card_mask = str(params.get('pg_card_pan') or payment.card_mask)[:32]
    payment.card_type = str(params.get('pg_card_brand') or payment.card_type)[:32]
    fields = ['bank_transaction_id', 'card_mask', 'card_type', 'postlink_payload', 'updated_at']
    if params.get('pg_failure_description'):
        payment.reason = str(params['pg_failure_description'])[:255]
        fields.append('reason')
    payment.postlink_payload = dict(params)
    # Только поля колбэка: копия могла устареть (платёж уже «Оплачен»
    # параллельной сверкой) — её статус/paid_at/amount_mismatch не пишем.
    payment.save(update_fields=fields)

    result = str(params.get('pg_result') or '')
    can_reject = str(params.get('pg_can_reject') or '0') == '1'
    if result == '1':
        if str(params.get('pg_testing_mode') or '0') == '1' and not payment.test_mode:
            # Тестовая операция не может оплатить боевой заказ.
            logger.error('Freedom Pay %s: тестовая оплата боевого заказа — не отмечаю', order_id)
            payment.reason = 'test payment for live order'
            payment.save(update_fields=['reason', 'updated_at'])
            return _decline(payment, can_reject, 'Test payment for a live order')
        amount = _to_decimal(params.get('pg_amount'))
        currency = str(params.get('pg_currency') or payment.currency)
        if amount != payment.amount or currency != payment.currency:
            logger.error('Freedom Pay %s: оплачено %s %s, а заказ на %s %s — не отмечаю оплату',
                         order_id, amount, currency, payment.amount, payment.currency)
            payment.bank_status = 'success'
            payment.reason = f'Сумма в Freedom Pay {amount} {currency} ≠ {payment.amount}'
            payment.save(update_fields=['bank_status', 'reason', 'updated_at'])
            return _decline(payment, can_reject, 'Сумма оплаты не совпадает с чеком')
        if _only_blocked(params):
            # Двухстадийная схема у магазина: сумма заблокирована, не списана.
            # Чек отметит сверка get_status3.php, когда появится pg_captured=1.
            logger.warning('Freedom Pay %s: колбэк об оплате с pg_captured=0 — чек не отмечаю', order_id)
            payment.bank_status = 'authorized'
            payment.save(update_fields=['bank_status', 'updated_at'])
            return 'ok', 'accepted'
        mark_paid(payment, _tx(params))
    elif result == '0' and payment.status == EpayPayment.STATUS_NEW:
        # Условно в БД: устаревшая копия «new» не затирает уже оплаченный платёж.
        mark_failed(payment, bank_status='failed')
    return 'ok', 'accepted'


def _decline(payment, can_reject, description):
    """Ответ на неподходящую оплату: отказ, если Freedom Pay его допускает
    (деньги вернутся клиенту), иначе — принять и разобрать вручную.
    «Неудачный» — условно в БД: если платёж тем временем стал «Оплачен»
    (или уже разложен по позициям), не трогаем его и не отказываемся."""
    if payment.status == EpayPayment.STATUS_PAID or not can_reject:
        return 'ok', 'accepted'
    if not mark_failed(payment, bank_status='rejected') and (
            payment.status == EpayPayment.STATUS_PAID or payment.item_payments.exists()):
        return 'ok', 'accepted'
    return 'rejected', description


def result_response(script, status, description):
    """Подписанный XML-ответ на колбэк."""
    body = {'pg_status': status, 'pg_description': description, 'pg_salt': secrets.token_hex(8)}
    body['pg_sig'] = sign(script, body)
    inner = ''.join(f'<{k}>{escape(str(v))}</{k}>' for k, v in body.items())
    return f'<?xml version="1.0" encoding="utf-8"?><response>{inner}</response>'
