from register.models import UserProfile


def can_use_mcp(user):
    """Суперпользователь или главный администратор (активный)."""
    if user is None or not getattr(user, 'is_active', False):
        return False
    from myprofile.permissions import role_of
    return bool(user.is_superuser or role_of(user) == UserProfile.ROLE_MAIN_ADMIN)
