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
_PARAM = re.compile(r'(?<![\w.-])([\w.-][\w.-]{0,200})=([^&\s\'"]+)')
# Значение может содержать «,»/«;» (секрет не обрезается); разрыв — только перед новой парой «имя=».
_PARAM_SPLIT = re.compile(r'([,;])(?=[\w.-]{1,200}=)')
# Пары «имя=» внутри значения обычного параметра (a=x(token=…), a=x/sessionid=…).
_EMBEDDED = re.compile(r'(?<![\w.-])([\w.-]{1,200})=([^&\s\'",;()]*)')
# Подстрока в имени: длинные слова. Короткие слова — только целым куском имени.
_PARAM_SENSITIVE = ('token', 'secret', 'pass', 'pwd', 'session', 'signature')
_PARAM_SHORT = frozenset({'pin', 'sig', 'otp', 'auth', 'cred', 'key'})
_SAFE_PREFIXES = ('shipping', 'consign')
SAFE_PARAMS = frozenset({
    'status_code', 'track_code', 'trackcode', 'qr_code', 'promo_code', 'postcode', 'post_code',
    'zip_code', 'country_code', 'currency_code', 'error_code', 'http_code', 'response_code',
    'keyword', 'keywords', 'hotkey', 'design', 'assigned', 'assigned_to', 'pinned', 'spinner',
    'passenger', 'compass', 'bypass_cache', 'barcode', 'postal_code', 'region_code', 'pvz_code',
    'branch_code', 'unicode', 'credit', 'author'})
_VERSION_CTX = re.compile(
    r'(?<![A-Za-z])(?:python|version|ver|v|release|django|node|pip|build|py)[\s:=]*$', re.I)
_MONEY_CTX = re.compile(r'(?<![A-Za-z0-9_])(?:amount|sum|price|total)(?:_[a-z]+)?=\s*$', re.I)
_WORD_TOKEN = re.compile(r'[A-Z]+s(?![a-z])|[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+')


def _param_is_secret(name):
    low = name.strip('_-.').lower().replace('-', '_').replace('.', '_')
    if not low or low in SAFE_PARAMS:
        return False
    strong = (any(w in low for w in _PARAM_SENSITIVE) or low.endswith(('key', 'keys'))
              or 'cred' in low or low.startswith('auth'))
    if low.startswith(_SAFE_PREFIXES) and not strong:
        return False
    if strong or low.endswith('code'):
        return True
    pieces = {p.lower() for p in _WORD_TOKEN.findall(name)}
    return bool(pieces & _PARAM_SHORT)


def _mask_param_match(m):
    out = []
    for seg in _PARAM_SPLIT.split(m.group(0)):
        name, eq, value = seg.partition('=')
        if eq and _param_is_secret(name):
            trail = '' if value.startswith('(') else value[len(value.rstrip(')')):]
            out.append(f"{name}=***{trail}")
        elif eq:
            out.append(f"{name}={_EMBEDDED.sub(_mask_embedded_match, value)}")
        else:
            out.append(seg)
    return ''.join(out)


def _mask_embedded_match(m):
    if _param_is_secret(m.group(1)):
        return f"{m.group(1)}=***"
    return m.group(0)


_EMAIL = re.compile(
    r'(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,255}\.[A-Za-z]{2,24}')
_PHONE = re.compile(
    r'(?<![\w+.])(\+7|%2B7|8|7)[ \t-]?\(?\d{3}\)?[ \t-]?\d{3}[ \t-]?\d{2}[ \t-]?\d{2}(?!\d|\.\d)',
    re.I)
_IPV4 = re.compile(r'(?<![\d.])(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?![\d]|\.\d)')
_PASSWORD = re.compile(r'(password\s{0,20}=\s{0,20})[^\s&;,\'"]+', re.I)
_SENSITIVE_WORDS = frozenset({'phone', 'email', 'ip', 'password', 'token', 'secret'})


def _key_segments(key):
    """Сегменты ключа: camelCase/акронимы, дефисы, подчёркивания; множественное число → единственное."""
    key = str(key)[:200]
    segs = set()
    for part in _WORD_TOKEN.findall(key):
        part = part.lower()
        segs.add(part)
        if part.endswith('s') and part[:-1] in _SENSITIVE_WORDS:
            segs.add(part[:-1])
    joined = re.sub(r'[^a-z0-9]', '', key.lower())
    for word in ('phone', 'email', 'password', 'token', 'secret'):
        if joined.endswith(word) or joined.endswith(word + 's'):
            segs.add(word)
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
    text = _PARAM.sub(_mask_param_match, text)
    text = _EMAIL.sub(lambda m: mask_email(m.group(0)), text)
    text = _PHONE.sub(_mask_phone_match, text)
    return _IPV4.sub(_mask_ipv4_match, text)


def _mask_phone_match(m):
    raw = m.group(0)
    plain_number = not re.search(r'[^\d]', raw)
    if plain_number and _MONEY_CTX.search(m.string[max(0, m.start() - 30):m.start()]):
        return raw
    if m.group(1).upper() not in ('+7', '%2B7'):
        digits = re.sub(r'\D', '', raw)
        has_sep = digits != raw
        if not has_sep and digits[1] != '7':
            return raw
    return mask_phone(re.sub('%2B', '', raw, flags=re.I))


def _mask_ipv4_match(m):
    before = m.string[max(0, m.start() - 20):m.start()]
    if _VERSION_CTX.search(before):
        return m.group(0)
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
