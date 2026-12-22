from django.shortcuts import render, redirect
from django.contrib.auth.models import User
from django.contrib import messages
from django.db import transaction
from django.core.mail import send_mail
from django.conf import settings
from register.models import PendingRegistration, UserProfile
from django.utils.translation import gettext as _
from myprofile.permissions import role_grants
from myprofile.views.utils import find_owner_by_login


def _can_confirm(user):
    """HR-флаг ИЛИ роль с правом на страницу «Подтверждение пользователей»."""
    if not user.is_authenticated:
        return False
    try:
        if user.userprofile.is_hr:
            return True
    except UserProfile.DoesNotExist:
        pass
    return role_grants(user, 'confirm')


def confirm_view(request):
    if not _can_confirm(request.user):
        return redirect('profile')

    registrations = list(PendingRegistration.objects.all().order_by('-created_at'))
    # Логин заявки совпадает с неактивным аккаунтом (создан приходом товаров): при
    # одобрении этот аккаунт со всеми посылками достанется заявителю — показываем менеджеру.
    for r in registrations:
        existing = find_owner_by_login(r.login)
        r.existing_account = existing if existing and not existing.is_active else None
        if r.existing_account:
            r.existing_tracks = r.existing_account.trackcode_set.count()
    return render(request, 'desktop/register_confirmation.html', {"registrations": registrations})


def approve_registration(request, reg_id):
    if not _can_confirm(request.user):
        return redirect('profile')
    if request.method != 'POST':
        # Одобрение по ссылке (GET) обходило бы защиту CSRF — только кнопка на странице
        return redirect('confirm')

    with transaction.atomic():
        # Блокируем заявку: повторный клик / второй оператор ждёт и видит, что её уже нет
        reg = PendingRegistration.objects.select_for_update().filter(id=reg_id).first()
        if reg is None:
            messages.info(request, _("Заявка уже обработана."))
            return redirect('confirm')

        # Без учёта регистра: призрак «ivan», созданный приходом, — тот же клиент «IVAN»
        existing_user = find_owner_by_login(reg.login)
        if existing_user and existing_user.is_active:
            messages.error(
                request,
                _("Пользователь с логином %(login)s уже существует. Отклоните заявку или свяжитесь с клиентом.")
                % {'login': reg.login},
            )
            return redirect('confirm')

        _activate_from_registration(reg, existing_user)
        reg_email, reg_first_name, reg_login = reg.email, reg.first_name, reg.login
        reg.delete()

    # Отправляем email о подтверждении (после коммита — сбой почты не откатывает подтверждение)
    if reg_email:
        try:
            send_mail(
                subject='Inter Cargo — Ваша заявка одобрена',
                message=(
                    f'Здравствуйте, {reg_first_name}!\n\n'
                    f'Ваша заявка на регистрацию в Inter Cargo одобрена.\n'
                    f'Теперь вы можете войти в личный кабинет, используя ваш логин: {reg_login}\n\n'
                    f'С уважением,\nКоманда Inter Cargo'
                ),
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[reg_email],
                fail_silently=True,
            )
        except Exception:
            pass

    messages.success(request, _("Пользователь успешно подтверждён."))
    return redirect('confirm')


def _activate_from_registration(reg, existing_user):
    """Создаёт пользователя по заявке или активирует неактивного
    (созданного при приходе товаров). Возвращает пользователя."""
    if existing_user and not existing_user.is_active:
        # Обновляем существующего пользователя; логин — как в заявке (призрак
        # прихода мог быть создан в другом регистре, а вход ищет логин точно)
        existing_user.username = reg.login
        existing_user.set_password(reg.password)
        existing_user.first_name = reg.first_name
        existing_user.last_name = reg.last_name
        existing_user.email = reg.email
        existing_user.is_active = True
        existing_user.save()
        user = existing_user

        try:
            profile = user.userprofile
            profile.phone = reg.phone
            profile.pickup = reg.pickup
            profile.is_registered = True
            profile.save()
        except UserProfile.DoesNotExist:
            UserProfile.objects.create(
                user=user,
                phone=reg.phone,
                pickup=reg.pickup,
                is_registered=True,
            )
    else:
        # Создаём нового User
        user = User.objects.create_user(
            username=reg.login,
            password=reg.password,
            first_name=reg.first_name,
            last_name=reg.last_name,
            email=reg.email
        )
        UserProfile.objects.create(
            user=user,
            phone=reg.phone,
            pickup=reg.pickup
        )

    return user


def reject_registration(request, reg_id):
    if not _can_confirm(request.user):
        return redirect('profile')

    reg = PendingRegistration.objects.filter(id=reg_id).first()
    if reg is None:
        messages.info(request, _("Заявка уже обработана."))
        return redirect('confirm')
    reason = request.POST.get('reason', '').strip() if request.method == 'POST' else ''

    # Отправляем email об отклонении
    if reg.email:
        try:
            reason_text = f'\nПричина: {reason}\n' if reason else '\n'
            send_mail(
                subject='Inter Cargo — Ваша заявка отклонена',
                message=(
                    f'Здравствуйте, {reg.first_name}!\n\n'
                    f'К сожалению, ваша заявка на регистрацию в Inter Cargo была отклонена.\n'
                    f'{reason_text}\n'
                    f'Вы можете попробовать зарегистрироваться повторно или связаться с нами.\n\n'
                    f'С уважением,\nКоманда Inter Cargo'
                ),
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[reg.email],
                fail_silently=True,
            )
        except Exception:
            pass

    reg.delete()
    messages.success(request, _("Заявка отклонена."))
    return redirect('confirm')
