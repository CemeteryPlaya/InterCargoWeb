#!/usr/bin/env python3
"""Клиент и наблюдатель MCP-сервера InterCargo для сеанса Claude Code.

Только стандартная библиотека: файл запускается отдельно от проекта
(`python ops/mcp_client.py --help`), без Django.

  watch  — раз в N секунд опрашивает сайт и печатает по строке на событие
           (запускается под Monitor в сеансе Claude Code);
  call   — разовый вызов инструмента MCP; действия — только с --allow-action.

Ключ читается из файла (по умолчанию ~/.intercargo/mcp-token) и никогда не
печатается. С --no-auth файл ключа не читается и заголовок Authorization не
ставится: его добавляет прокси облачного окружения (сетевой секрет ночной
задачи, ops/autofix/SETUP.txt). Тексты ошибок клиентов сайта в строки событий
не попадают.
"""
import argparse
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

DEFAULT_URL = 'https://cargointer.kz'
DEFAULT_TOKEN_FILE = os.path.join(os.path.expanduser('~'), '.intercargo', 'mcp-token')
ACTION_TOOLS = {
    'sync_payment', 'retry_telegram_notifications', 'resolve_error',
    'ignore_error', 'notify_owner_plan', 'report_fix_result', 'send_report',
    'pause_notifications', 'resume_notifications',
}
FAIL_THRESHOLD = 2
MAX_VALUE_LEN = 120
MAX_EVENTS_PER_POLL = 10
MIN_INTERVAL = 10
STATE_TTL = 7 * 24 * 3600
SEEN_KEY = '_seen'
_UNSAFE = re.compile(r'[^A-Za-z0-9_.:/-]')
_NET_ERRORS = (urllib.error.URLError, OSError, ValueError, http.client.HTTPException)


class BadResponse(Exception):
    pass


def load_token(path):
    try:
        with open(os.path.expanduser(path), encoding='utf-8-sig') as fh:
            token = fh.read().strip()
    except (OSError, UnicodeError):
        token = ''
    if not token:
        print(f"Файл ключа MCP не найден или пуст: {path}", file=sys.stderr)
        raise SystemExit(1)
    return token


def _decode(body, content_type=''):
    if isinstance(body, bytes):
        body = body.decode('utf-8', errors='replace')
    body = body.strip()
    if 'text/event-stream' in content_type.lower():  # SSE: берём последний data
        datas = [ln[5:].strip() for ln in body.splitlines() if ln.startswith('data:')]
        body = datas[-1] if datas else ''
    return json.loads(body)


def _fetch(req, timeout):
    """Открывает запрос, возвращает (тело, Content-Type)."""
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read()
        headers = getattr(resp, 'headers', None)
        ctype = headers.get('Content-Type', '') if headers is not None else ''
    return body, ctype if isinstance(ctype, str) else ''


def rpc(url, token, method, params, timeout=15):
    """JSON-RPC вызов `<url>/mcp/`; возвращает разобранный ответ (dict).

    token=None — без заголовка Authorization (его ставит прокси окружения, --no-auth).
    """
    payload = {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}
    headers = {'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream'}
    if token is not None:
        headers['Authorization'] = f'Bearer {token}'
    req = urllib.request.Request(
        url.rstrip('/') + '/mcp/', data=json.dumps(payload).encode('utf-8'), method='POST',
        headers=headers)
    return _decode(*_fetch(req, timeout))


def _clean(value):
    return _UNSAFE.sub('_', str(value if value is not None else ''))[:MAX_VALUE_LEN]


def diff_events(prev_state, errors):
    """Строки событий для новых/изменившихся групп и новое состояние {id: last_alert_at}.

    Состояние дополняется, а не заменяется: группы, пропавшие из выдачи, не теряются.
    """
    lines, state = [], dict(prev_state)
    for err in errors:
        key = str(err.get('id'))
        alerted = err.get('last_alert_at')
        was_known = key in prev_state
        previous = prev_state.get(key)
        state[key] = alerted
        if not alerted or (was_known and previous == alerted):
            continue
        lines.append(f"ERROR id={_clean(err.get('id'))} process={_clean(err.get('process'))} "
                     f"count={_clean(err.get('count'))} exc={_clean(err.get('exc_type'))} "
                     f"at={_clean(err.get('location'))}")
    return lines, state


def _save_state(path, state):
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    tmp = f"{path}.tmp"
    try:
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(state, fh)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _load_state(path):
    try:
        with open(path, encoding='utf-8') as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _status_of(exc):
    if isinstance(exc, urllib.error.HTTPError):
        return str(exc.code)
    if isinstance(exc, (BadResponse, ValueError)):
        return 'bad_response'
    return 'network'


class Watcher:
    def __init__(self, url, token, state_path, timeout=15):
        self.url = url
        self.token = token
        self.state_path = state_path
        self.timeout = timeout
        self.state = _load_state(state_path)
        self.seen = {}
        if self.state is not None:
            raw = self.state.pop(SEEN_KEY, None)
            if isinstance(raw, dict):
                self.seen = {k: v for k, v in raw.items() if isinstance(v, (int, float))}
        self.site_fails = 0
        self.site_down = False
        self.mcp_fails = 0
        self.mcp_down = False

    def _check_site(self):
        try:
            req = urllib.request.Request(self.url.rstrip('/') + '/healthz/', method='GET')
            _fetch(req, self.timeout)
            ok = True
        except _NET_ERRORS:
            ok = False
        lines = []
        if ok:
            self.site_fails = 0
            if self.site_down:
                self.site_down = False
                lines.append('SITE_UP')
        else:
            self.site_fails += 1
            if self.site_fails >= FAIL_THRESHOLD and not self.site_down:
                self.site_down = True
                lines.append('SITE_DOWN')
        return ok, lines

    def _fetch_errors(self):
        resp = rpc(self.url, self.token, 'tools/call',
                   {'name': 'list_errors', 'arguments': {'status': 'open', 'limit': 50}}, self.timeout)
        result = resp.get('result') if isinstance(resp, dict) else None
        if not isinstance(result, dict) or result.get('isError'):
            raise BadResponse()
        structured = result.get('structuredContent')
        errors = structured.get('errors') if isinstance(structured, dict) else None
        if not isinstance(errors, list) or not all(isinstance(e, dict) for e in errors):
            raise BadResponse()
        return errors

    def _persist(self):
        data = dict(self.state)
        data[SEEN_KEY] = self.seen
        try:
            _save_state(self.state_path, data)
        except OSError:
            pass

    def poll_once(self):
        ok, lines = self._check_site()
        if not ok:
            return lines
        try:
            errors = self._fetch_errors()
        except (*_NET_ERRORS, BadResponse):
            exc = sys.exc_info()[1]
            self.mcp_fails += 1
            if self.mcp_fails >= FAIL_THRESHOLD and not self.mcp_down:
                self.mcp_down = True
                lines.append(f"MCP_UNAVAILABLE status={_status_of(exc)}")
            return lines
        self.mcp_fails = 0
        if self.mcp_down:
            self.mcp_down = False
            lines.append('MCP_OK')
        now = time.time()
        if self.state is None:
            if errors:
                lines.append(f'BACKLOG n={len(errors)}')
            self.state = {str(e.get('id')): e.get('last_alert_at') for e in errors}
        else:
            events, self.state = diff_events(self.state, errors)
            lines.extend(events[:MAX_EVENTS_PER_POLL])
            if len(events) > MAX_EVENTS_PER_POLL:
                lines.append(f'MORE n={len(events) - MAX_EVENTS_PER_POLL}')
        for err in errors:
            self.seen[str(err.get('id'))] = now
        for key in [k for k in self.state if now - self.seen.setdefault(k, now) > STATE_TTL]:
            self.state.pop(key, None)
            self.seen.pop(key, None)
        self._persist()
        return lines


def _token_for(args):
    """Ключ из файла; с --no-auth — None, файл не читается."""
    return None if args.no_auth else load_token(args.token_file)


def _cmd_watch(args):
    token = _token_for(args)
    state_path = args.state or os.path.join(os.path.dirname(os.path.abspath(
        os.path.expanduser(args.token_file))), 'watch-state.json')
    watcher = Watcher(args.url, token, state_path)
    interval = max(MIN_INTERVAL, args.interval)
    watcher_faulty = False
    try:
        while True:
            try:
                lines = watcher.poll_once()
                watcher_faulty = False
            except Exception as exc:  # наблюдатель не должен падать
                lines = [] if watcher_faulty else [f"WATCHER_ERROR type={_clean(type(exc).__name__)}"]
                watcher_faulty = True
            for line in lines:
                print(line, flush=True)
            if args.once:
                return 0
            time.sleep(interval)
    except KeyboardInterrupt:
        return 0


def _cmd_call(args):
    if args.tool in ACTION_TOOLS and not args.allow_action:
        print(f"Инструмент {args.tool} меняет состояние: нужен флаг --allow-action", file=sys.stderr)
        return 2
    try:
        arguments = json.loads(args.arguments)
    except ValueError:
        print("Аргументы должны быть JSON-объектом", file=sys.stderr)
        return 2
    if not isinstance(arguments, dict):
        print("Аргументы должны быть JSON-объектом", file=sys.stderr)
        return 2
    token = _token_for(args)
    try:
        resp = rpc(args.url, token, 'tools/call', {'name': args.tool, 'arguments': arguments})
    except _NET_ERRORS as exc:
        status = _status_of(exc)
        print(f"Запрос не удался: {status}", file=sys.stderr)
        return 1
    if isinstance(resp, dict) and 'error' in resp:
        message = resp['error'].get('message', '') if isinstance(resp['error'], dict) else ''
        print(f"Ошибка протокола: {message}", file=sys.stderr)
        return 1
    result = resp.get('result', resp) if isinstance(resp, dict) else resp
    if not isinstance(result, dict):
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if result.get('isError'):
        content = result.get('content')
        text = ' '.join(c.get('text', '') for c in content if isinstance(c, dict)) \
            if isinstance(content, list) else ''
        print(text or 'Ошибка инструмента', file=sys.stderr)
        return 1
    structured = result.get('structuredContent')
    if structured is None:
        structured = result
    print(json.dumps(structured, ensure_ascii=False, indent=2))
    return 0


def build_parser():
    parser = argparse.ArgumentParser(description="Клиент MCP InterCargo для сеанса Claude Code")
    parser.add_argument('--url', default=DEFAULT_URL, help=f"адрес сайта (по умолчанию {DEFAULT_URL})")
    parser.add_argument('--token-file', default=DEFAULT_TOKEN_FILE, help="файл с ключом MCP")
    parser.add_argument('--no-auth', action='store_true', dest='no_auth',
                        help="не читать ключ и не ставить Authorization (ключ добавляет прокси окружения)")
    sub = parser.add_subparsers(dest='command', required=True)
    watch = sub.add_parser('watch', help="следить за ошибками и состоянием сайта")
    watch.add_argument('--interval', type=int, default=60, help="период опроса, с")
    watch.add_argument('--state', default=None, help="файл состояния (по умолчанию рядом с ключом)")
    watch.add_argument('--once', action='store_true', help="один опрос и выход")
    watch.set_defaults(func=_cmd_watch)
    call = sub.add_parser('call', help="вызвать инструмент MCP")
    call.add_argument('--allow-action', action='store_true', help="разрешить действия, меняющие состояние")
    call.add_argument('tool')
    call.add_argument('arguments', nargs='?', default='{}', help="JSON-объект аргументов")
    call.set_defaults(func=_cmd_call)
    return parser


def _setup_streams():
    """UTF-8 на выводе: консоли Windows (cp1251) иначе искажают русский текст."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='replace')


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        return 0


if __name__ == '__main__':
    _setup_streams()
    sys.exit(main())
