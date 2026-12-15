import json
import time
from urllib.parse import urlsplit

from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.http.request import validate_host
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt

from ops import ratelimit
from ops.access import can_use_mcp
from ops.masking import mask_arguments, scrub_secrets
from ops.mcp.protocol import SUPPORTED_VERSIONS, handle_message
from ops.mcp.registry import TOOLS, ToolContext
from ops.models import McpCallLog, McpToken

READ_ONLY_TEXT = "Этот ключ только для чтения: действия не разрешены"


def _rpc_error(status, code, message, msg_id=None):
    return JsonResponse(
        {'jsonrpc': '2.0', 'id': msg_id, 'error': {'code': code, 'message': message}}, status=status)


def _bearer(request):
    header = request.headers.get('Authorization', '')
    scheme, _, value = header.partition(' ')
    if scheme.lower() != 'bearer' or not value.strip():
        return None
    return value.strip()


def _log(token, name, arguments, ok, error, duration_ms):
    McpCallLog.objects.create(
        token=token, tool=str(name)[:100], arguments=mask_arguments(arguments) if isinstance(arguments, dict) else {},
        ok=ok, error=scrub_secrets(error)[:2000], duration_ms=duration_ms)


def _result_error_text(response):
    result = (response or {}).get('result')
    if result is None:
        return (response or {}).get('error', {}).get('message', '')
    if result.get('isError'):
        return result['content'][0]['text']
    return ''


def _call_tool(token, user, request, message):
    """tools/call: действия по ключу, вызов, журнал."""
    params = message.get('params') if isinstance(message.get('params'), dict) else {}
    name = params.get('name')
    arguments = params.get('arguments') or {}
    spec = TOOLS.get(name) if isinstance(name, str) else None
    started = time.monotonic()
    if spec is not None and spec.action and not token.allow_actions:
        response = {'jsonrpc': '2.0', 'id': message['id'], 'result': {
            'content': [{'type': 'text', 'text': READ_ONLY_TEXT}], 'isError': True}}
    else:
        response = handle_message(message, ToolContext(token=token, user=user, request=request))
    duration = int((time.monotonic() - started) * 1000)
    error = _result_error_text(response)
    if isinstance(name, str):
        _log(token, name, arguments, ok=not error, error=error, duration_ms=duration)
    return response


@csrf_exempt
@never_cache
def mcp_endpoint(request):
    if request.method != 'POST':
        response = HttpResponse(status=405)
        response['Allow'] = 'POST'
        return response

    origin = request.headers.get('Origin')
    if origin and not validate_host(urlsplit(origin).hostname or '', settings.ALLOWED_HOSTS):
        return _rpc_error(403, -32000, "Forbidden origin")

    raw = _bearer(request)
    token = McpToken.authenticate(raw)
    if token is None:
        response = _rpc_error(401, -32000, "Unauthorized")
        response['WWW-Authenticate'] = 'Bearer'
        return response
    if not can_use_mcp(token.user):
        return _rpc_error(403, -32000, "Forbidden")

    version = request.headers.get('MCP-Protocol-Version')
    if version and version not in SUPPORTED_VERSIONS:
        return _rpc_error(400, -32600, "Unsupported MCP-Protocol-Version")

    try:
        message = json.loads(request.body.decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        return _rpc_error(400, -32700, "Parse error")
    if not isinstance(message, dict):
        return _rpc_error(400, -32600, "Batch requests are not supported")

    McpToken.objects.filter(pk=token.pk).update(last_used_at=timezone.now())

    if message.get('method') == 'tools/call' and 'id' in message and message.get('jsonrpc') == '2.0':
        if not ratelimit.allow(token.pk):
            return _rpc_error(429, -32000, "Rate limit exceeded", message.get('id'))
        response = _call_tool(token, token.user, request, message)
    else:
        response = handle_message(message, ToolContext(token=token, user=token.user, request=request))

    if response is None:
        return HttpResponse(status=202)
    return JsonResponse(response, json_dumps_params={'ensure_ascii': False})
