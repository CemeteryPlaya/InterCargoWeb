import os
import re

_SECRET_NAME = re.compile(r'KEY|SECRET|TOKEN|PASSWORD|PASS', re.I)
_AUTH = re.compile(r'(Authorization\s*:\s*)[^\r\n]*', re.I)
_BEARER = re.compile(r'(Bearer\s+)[A-Za-z0-9._~+/=-]+', re.I)
_QUOTED_KV = re.compile(
    r'''(["']?[\w-]*(?:authorization|password)["']?\s*[:=]\s*)(["'])(.*?)\2''', re.I)
_PASSWORD = re.compile(r'(password\s*=\s*)[^\s&;,\'"]+', re.I)
_SENSITIVE_KEYS = re.compile(r'(^|_)(phone|email|ip|password|token|secret)(_|$)', re.I)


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
    text = _AUTH.sub(r'\1***', text)
    text = _BEARER.sub(r'\1***', text)
    return _PASSWORD.sub(r'\1***', text)


def _mask_by_key(key, value):
    """Маска значения под чувствительным ключом; None — ключ не чувствительный."""
    k = str(key).lower()
    if not _SENSITIVE_KEYS.search(k):
        return None
    if isinstance(value, (dict, list, tuple)):
        return '***'
    if value is None or isinstance(value, bool):
        return value
    text = str(value)
    segs = set(k.split('_'))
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
