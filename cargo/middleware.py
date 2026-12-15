from django.conf import settings
from django.http import HttpResponseForbidden
from django.utils import translation
from django.utils.translation import gettext as _


class SyncLanguageToProfileMiddleware:
    """Syncs django_language cookie to UserProfile.language on each request."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        user = getattr(request, 'user', None)
        if user is not None and user.is_authenticated:
            lang = translation.get_language() or 'ru'
            try:
                profile = request.user.userprofile
                if profile.language != lang:
                    profile.language = lang
                    profile.save(update_fields=['language'])
            except Exception:
                pass
        return response


class RosettaReadOnlyMiddleware:
    """На проде Rosetta только для чтения: POST на /rosetta/ запрещён.

    Переводы правятся локально и выкатываются через git; правка на сервере
    затёрлась бы следующим выкатом. Включается ROSETTA_WRITE_ENABLED=True.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if (
            request.method == 'POST'
            and request.path_info.startswith('/rosetta/')
            and not settings.ROSETTA_WRITE_ENABLED
        ):
            return HttpResponseForbidden(_(
                'Редактирование переводов на этом сервере отключено: '
                'переводы правятся локально и выкатываются через git.'
            ))
        return self.get_response(request)
