import os
import re

_SECRET_NAME = re.compile(r'KEY|SECRET|TOKEN|PASSWORD|PASS', re.I)
_AUTH = re.compile(r'(Authorization\s*:\s*)[^\r\n]*', re.I)
_PASSWORD = re.compile(r'(password\s*=\s*)[^\s&;,\'"]+', re.I)
_SENSITIVE_KEYS = re.compile(r'phone|email|ip|password|token|secret', re.I)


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
    value = str(value)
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
    for name, val in env.items():
        if val and len(val) >= 8 and _SECRET_NAME.search(name):
            text = text.replace(val, '***')
    text = _AUTH.sub(r'\1***', text)
    return _PASSWORD.sub(r'\1***', text)


def _mask_by_key(key, value):
    k = str(key).lower()
    if not isinstance(value, str):
        return None
    if 'phone' in k:
        return mask_phone(value)
    if 'email' in k:
        return mask_email(value)
    if k == 'ip' or k.endswith('_ip') or k.startswith('ip_'):
        return mask_ip(value)
    if _SENSITIVE_KEYS.search(k):
        return '***'
    return None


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
