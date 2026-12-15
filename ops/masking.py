import os
import re

_SECRET_NAME = re.compile(r'KEY|SECRET|TOKEN|PASSWORD|PASS', re.I)
_AUTH = re.compile(r'(Authorization[ \t]{0,20}:[ \t]{0,20})[^\r\n]*', re.I)
_BEARER = re.compile(r'(Bearer[ \t]{1,20})[A-Za-z0-9._~+/=-]+', re.I)
_KV_PREFIX = (
    r'''(?<![\w-])["']?[\w-]{0,40}?(?:authorization|password)["']?\s{0,20}[:=]\s{0,20}''')
_QUOTED_KV = re.compile(r'(' + _KV_PREFIX + r')(["\'])(.{0,500}?)\2', re.I)
# Значение без закрывающей кавычки в пределах 500 символов — закрываем остаток строки.
_UNCLOSED_KV = re.compile(r'(' + _KV_PREFIX + r')(["\'])(?!.{0,500}?\2)[^\r\n]*', re.I)
_PARAM = re.compile(
    r'(?<![\w.-])([\w.-]{0,40}?(?:token|key|secret|session|password|sig|signature|code)[\w.-]{0,20})'
    r'=[^&\s\'"]+', re.I)
_EMAIL = re.compile(
    r'(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,255}\.[A-Za-z]{2,24}')
_PHONE = re.compile(
    r'(?<![\w+])(?:\+7|8|7)(?:[ \t\-()]{0,3}\d){10}(?!\d)')
_IPV4 = re.compile(r'(?<![\d.])(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?![\d]|\.\d)')
_PASSWORD = re.compile(r'(password\s{0,20}=\s{0,20})[^\s&;,\'"]+', re.I)
_SENSITIVE_WORDS = frozenset({'phone', 'email', 'ip', 'password', 'token', 'secret'})
_CAMEL = re.compile(r'(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])')


def _key_segments(key):
    """Сегменты ключа: camelCase, дефисы и подчёркивания; множественное число → единственное."""
    parts = re.split(r'[^A-Za-z0-9]+', _CAMEL.sub('_', str(key)[:200]))
    segs = set()
    for part in parts:
        part = part.lower()
        if not part:
            continue
        segs.add(part)
        if part.endswith('s') and part[:-1] in _SENSITIVE_WORDS:
            segs.add(part[:-1])
    return segs


def mask_phone(value):
    if not value:
        return ''
    digits = re.sub(r'\D', '', str(value))
    if len(digits) == 11 and digits[0] in '78':
        digits = digits[1:]
    if len(digits) != 10:
        return '***'
    return f"+7 {digits[:3]} *** ** {digits[-2:]}"


def mask_email(value):
    value = str(value or '')
    if '@' not in value:
        return '***'
    local, _, domain = value.rpartition('@')
    if not local or not domain:
        return '***'
    return f"{local[0]}***@{domain}"


def mask_ip(value):
    if not value:
        return ''
    value = str(value).strip()
    if value.count(':') == 1 and '.' in value:
        value = value.split(':')[0]
    if ':' in value:
        parts = value.split(':')
        return ':'.join(parts[:2]) + ':*'
    parts = value.split('.')
    if len(parts) == 4:
        return f"{parts[0]}.{parts[1]}.*.*"
    return '***'


def scrub_secrets(text, environ=None):
    if not text:
        return text
    env = os.environ if environ is None else environ
    text = str(text)
    secrets_ = sorted(
        {v for n, v in env.items() if v and len(v) >= 8 and _SECRET_NAME.search(n)},
        key=len, reverse=True)
    for val in secrets_:
        text = text.replace(val, '***')
    text = _QUOTED_KV.sub(lambda m: f"{m.group(1)}{m.group(2)}***{m.group(2)}", text)
    text = _UNCLOSED_KV.sub(lambda m: f"{m.group(1)}{m.group(2)}***", text)
    text = _AUTH.sub(r'\1***', text)
    text = _BEARER.sub(r'\1***', text)
    text = _PASSWORD.sub(r'\1***', text)
    text = _PARAM.sub(r'\1=***', text)
    text = _EMAIL.sub(lambda m: mask_email(m.group(0)), text)
    text = _PHONE.sub(lambda m: mask_phone(m.group(0)), text)
    return _IPV4.sub(_mask_ipv4_match, text)


def _mask_ipv4_match(m):
    octets = [int(g) for g in m.groups()]
    if max(octets) > 255 or m.group(0) in ('127.0.0.1', '0.0.0.0'):
        return m.group(0)
    return mask_ip(m.group(0))


def _mask_by_key(key, value):
    """Маска значения под чувствительным ключом; None — ключ не чувствительный."""
    segs = _key_segments(key) & _SENSITIVE_WORDS
    if not segs:
        return None
    if isinstance(value, (dict, list, tuple)):
        return '***'
    if value is None or isinstance(value, bool):
        return value
    text = str(value)
    if 'phone' in segs:
        return mask_phone(text)
    if 'email' in segs:
        return mask_email(text)
    if 'ip' in segs:
        return mask_ip(text)
    return '***'


def mask_arguments(obj):
    if isinstance(obj, dict):
        out = {}
        for key, val in obj.items():
            masked = _mask_by_key(key, val)
            out[key] = masked if masked is not None else mask_arguments(val)
        return out
    if isinstance(obj, (list, tuple)):
        return [mask_arguments(v) for v in obj]
    if isinstance(obj, str):
        return scrub_secrets(obj)
    return obj
