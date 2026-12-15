"""`/healthz/` — проверка жизни для выката (CI/CD).

Без авторизации: `SELECT 1` в БД, версия приложения и SHA релиза из файла
`REVISION` (его кладёт выкат; нет файла — `unknown`). При ошибке БД — 503 без
деталей. Файл читается один раз за жизнь процесса.
"""
from django.conf import settings
from django.db import connection
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

_UNSET = object()
_revision_cache = _UNSET


def _revision():
    global _revision_cache
    if _revision_cache is _UNSET:
        try:
            value = (settings.BASE_DIR / 'REVISION').read_text(encoding='utf-8').strip()
        except OSError:
            value = ''
        _revision_cache = value or 'unknown'
    return _revision_cache


def _reset_revision_cache():
    """Только для тестов."""
    global _revision_cache
    _revision_cache = _UNSET


@require_GET
@never_cache
def healthz(request):
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
            cursor.fetchone()
    except Exception:
        response = JsonResponse({'status': 'error'}, status=503)
    else:
        response = JsonResponse({
            'status': 'ok',
            'version': settings.APP_VERSION,
            'revision': _revision(),
        })
    response['Cache-Control'] = 'no-store'
    return response
