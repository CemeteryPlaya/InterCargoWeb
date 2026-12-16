from register.models import UserProfile


def can_use_mcp(user):
    """Суперпользователь или главный администратор (активный)."""
    if user is None or not getattr(user, 'is_active', False):
        return False
    from myprofile.permissions import role_of
    return bool(user.is_superuser or role_of(user) == UserProfile.ROLE_MAIN_ADMIN)


def require_mcp_user(view):
    """Доступ к владельческим страницам: аноним -> вход, без права -> 403."""
    from functools import wraps

    from django.contrib.auth.views import redirect_to_login
    from django.http import HttpResponseForbidden
    from django.utils.translation import gettext as _

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        if not can_use_mcp(request.user):
            return HttpResponseForbidden(_("Нет доступа."))
        return view(request, *args, **kwargs)
    return wrapper
