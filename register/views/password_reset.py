import secrets
import logging
from django.shortcuts import render
from django.http import JsonResponse
from django.views.decorators.http import require_POST
from django.contrib.auth.models import User
from myprofile.email_utils import send_mail_logged
from django.utils import timezone
from register.models import PasswordResetCode, BlockHistory
from django.utils.translation import gettext as _

logger = logging.getLogger(__name__)


def _mask_login(login):
    """ANDREY1234 -> A********4"""
    if len(login) <= 2:
        return login[0] + '*'
    return login[0] + '*' * (len(login) - 2) + login[-1]


def _mask_email(email):
    """andrey@mail.com -> a*****@mail.com"""
    if '@' not in email:
        return email
    local, domain = email.split('@', 1)
    if len(local) <= 1:
        return local + '@' + domain
    return local[0] + '*' * (len(local) - 1) + '@' + domain


def _generate_code():
    """Генерирует код вида 123-456"""
    digits = 100000 + secrets.randbelow(900000)
    return f"{digits // 1000:03d}-{digits % 1000:03d}"


def _find_user(identifier):
    """Ищет пользователя по логину."""
    identifier = identifier.strip()
    if not identifier:
        return None
    return User.objects.filter(username=identifier.upper()).first()


def password_reset_request(request):
    """GET: страница сброса. POST (AJAX): отправка кода на email."""
    if request.method == 'POST':
        identifier = request.POST.get('identifier', '').strip()
        if not identifier:
            return JsonResponse({'error': _('Введите логин.')}, status=400)

        user = _find_user(identifier)
        if not user:
            return JsonResponse({'error': _('Пользователь не найден.')}, status=404)

        if not user.email:
            return JsonResponse({'error': _('К этому аккаунту не привязан email. Обратитесь в поддержку.')}, status=400)

        # Rate limit: 1 минута между отправками
        now = timezone.now()
        last_code = PasswordResetCode.objects.filter(user=user).order_by('-created_at').first()
        if last_code and (now - last_code.created_at).total_seconds() < 60:
            remaining = 60 - int((now - last_code.created_at).total_seconds())
            return JsonResponse({
                'error': f'Подождите {remaining} сек. перед повторной отправкой.'
            }, status=429)

        # Генерируем и отправляем код
        code = _generate_code()
        PasswordResetCode.objects.create(user=user, code=code)

        try:
            send_mail_logged(
                'Inter Cargo — Код для сброса пароля',
                f'Здравствуйте!\n\nВаш код для сброса пароля: {code}\n\n'
                f'Код действителен 10 минут.\n\n'
                f'Если вы не запрашивали сброс пароля, проигнорируйте это письмо.\n\n'
                f'С уважением,\nКоманда Inter Cargo',
                [user.email],
                fail_silently=False,
            )
        except Exception as e:
            logger.error(f"Ошибка отправки кода сброса пароля пользователю {user.username}: {e}")
            return JsonResponse({'error': _('Не удалось отправить письмо. Попробуйте позже.')}, status=503)

        # Сохраняем в сессию
        request.session['reset_user_id'] = user.id
        # Подтверждение прежнего кода не переносится на новый запрос
        request.session.pop('reset_verified_user_id', None)
        request.session['reset_masked_login'] = _mask_login(user.username)
        request.session['reset_masked_email'] = _mask_email(user.email)

        return JsonResponse({
            'success': True,
            'masked_login': _mask_login(user.username),
            'masked_email': _mask_email(user.email),
        })

    return render(request, 'desktop/password_reset.html')


@require_POST
def password_reset_verify(request):
    """AJAX: проверка 6-значного кода."""
    user_id = request.session.get('reset_user_id')
    if not user_id:
        return JsonResponse({'error': _('Сессия истекла. Начните сброс заново.')}, status=400)

    code = request.POST.get('code', '').strip()
    if not code:
        return JsonResponse({'error': _('Введите код.')}, status=400)

    now = timezone.now()
    # Ищем последний неиспользованный код для этого пользователя
    reset_code = PasswordResetCode.objects.filter(
        user_id=user_id, is_used=False
    ).order_by('-created_at').first()

    if not reset_code:
        return JsonResponse({'error': _('Код не найден. Запросите новый код.')}, status=400)

    # Проверка срока (10 минут)
    if (now - reset_code.created_at).total_seconds() > 600:
        return JsonResponse({'error': _('Код истёк. Запросите новый.')}, status=400)

    # Проверка попыток
    if reset_code.attempts >= 5:
        return JsonResponse({'error': _('Слишком много попыток. Запросите новый код.')}, status=429)

    # Проверка кода
    if reset_code.code != code:
        reset_code.attempts += 1
        reset_code.save()
        if reset_code.attempts == 5:
            try:
                BlockHistory.log('reset', 'created', reset_code.user.username,
                                 attempts=reset_code.attempts, user=reset_code.user)
            except Exception:
                pass
        remaining = 5 - reset_code.attempts
        return JsonResponse({
            'error': f'Неверный код. Осталось попыток: {remaining}.'
        }, status=400)

    # Код верный
    reset_code.is_used = True
    reset_code.save()
    # Подтверждён код именно этого аккаунта: пароль меняется только у него
    request.session['reset_verified_user_id'] = reset_code.user_id

    return JsonResponse({'success': True})


@require_POST
def password_reset_set_password(request):
    """AJAX: установка нового пароля."""
    user_id = request.session.get('reset_user_id')
    verified_user_id = request.session.get('reset_verified_user_id')

    if not user_id or verified_user_id != user_id:
        return JsonResponse({'error': _('Сессия истекла. Начните сброс заново.')}, status=400)

    password = request.POST.get('password', '')
    password_confirm = request.POST.get('password_confirm', '')

    if len(password) < 6:
        return JsonResponse({'error': _('Пароль должен быть не менее 6 символов.')}, status=400)

    if password != password_confirm:
        return JsonResponse({'error': _('Пароли не совпадают.')}, status=400)

    try:
        user = User.objects.get(id=user_id)
    except User.DoesNotExist:
        return JsonResponse({'error': _('Пользователь не найден.')}, status=404)

    user.set_password(password)
    user.save()

    # Чистим сессию
    for key in ['reset_user_id', 'reset_masked_login', 'reset_masked_email', 'reset_verified_user_id']:
        request.session.pop(key, None)

    return JsonResponse({'success': True})
