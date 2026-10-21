"""Сервис → Перенос данных клиента: трек-коды, чеки (целиком, без пересоздания),
пакеты выдачи и прочее — с лишнего аккаунта клиента на основной.

Страница — таблица в два столбца «Откуда / Куда»: первая строка — пользователь,
вторая — все его данные. После переноса левый столбец пуст, в правом у
перенесённых записей статус «Успешно» / «Не успешно» (сверка по владельцу,
myprofile/client_transfer.verify_transfer). Итог переноса хранится в сессии.
Логика переноса — myprofile/client_transfer.py. Доступ — как у страницы «Сервис».
"""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.http import urlencode
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from myprofile.client_transfer import (
    TransferError, account_data, case_twins, duplicate_login_groups, find_user_by_login,
    transfer_client_data, transfer_snapshot, verify_transfer,
)
from myprofile.execution_validator import ExecutionValidationError
from myprofile.views.service import _can_access_service

RESULT_SESSION_KEY = 'client_transfer_result'


def _account_info(user):
    profile = getattr(user, 'userprofile', None)
    return {
        'user': user,
        'full_name': user.get_full_name(),
        'phone': getattr(profile, 'phone', '') or '',
        'pickup': getattr(profile, 'pickup', None),
        'is_registered': getattr(profile, 'is_registered', False),
    }


def _mark(sections, statuses):
    """Проставляет строкам статус переноса: True/False, None — строка не переносилась."""
    for sec in sections:
        kind = statuses.get(sec['key'], {})
        for row in sec['rows']:
            row['ok'] = kind.get(row['id'])


def _back(source_login='', target_login=''):
    url = reverse('service_client_transfer')
    if source_login or target_login:
        url += '?' + urlencode({'source': source_login, 'target': target_login})
    return redirect(url)


@login_required
def client_transfer_view(request):
    if not _can_access_service(request.user):
        return HttpResponseForbidden(_("У вас нет доступа к этой странице."))

    source_login = request.GET.get('source', '').strip()
    target_login = request.GET.get('target', '').strip()
    context = {
        'source_login': source_login,
        'target_login': target_login,
        'duplicate_groups': duplicate_login_groups(),
    }
    source = find_user_by_login(source_login) if source_login else None
    target = find_user_by_login(target_login) if target_login else None
    for login, user in ((source_login, source), (target_login, target)):
        if login and user is None:
            messages.error(request, _("Аккаунт «%(login)s» не найден (при логинах, отличающихся "
                                      "только регистром, введите логин точно).") % {'login': login})

    source_sections = account_data(source) if source else None
    target_sections = account_data(target) if target else None

    # Итог последнего переноса этой пары: статусы строк в обоих столбцах
    result = request.session.get(RESULT_SESSION_KEY)
    if (result and source and target
            and result['source_id'] == source.pk and result['target_id'] == target.pk):
        statuses, merged = verify_transfer(result['snapshot'], target)
        _mark(source_sections, statuses)
        _mark(target_sections, statuses)
        flat = [ok for kind in statuses.values() for ok in kind.values()] + [m['ok'] for m in merged]
        context['result'] = {
            'error': result.get('error', ''),
            'merged': merged,
            'cell_conflicts': result.get('cell_conflicts', []),
            'ok_count': sum(1 for ok in flat if ok),
            'fail_count': sum(1 for ok in flat if not ok),
        }

    if source is not None:
        context['source'] = _account_info(source)
        context['source_sections'] = source_sections
        context['source_total'] = sum(len(s['rows']) for s in source_sections)
        context['source_empty'] = context['source_total'] == 0
    if target is not None:
        context['target'] = _account_info(target)
        context['target_sections'] = target_sections
        context['target_empty'] = not any(s['rows'] for s in target_sections) and not (
            context.get('result') and context['result']['merged'])
    if source is not None and target is not None:
        context['same_account'] = source.pk == target.pk
        context['source_is_twin'] = case_twins(target).filter(pk=source.pk).exists()
    return render(request, 'desktop/service_client_transfer.html', context)


@login_required
@require_POST
def client_transfer_run(request):
    if not _can_access_service(request.user):
        return HttpResponseForbidden(_("У вас нет доступа."))

    source_login = request.POST.get('source', '').strip()
    target_login = request.POST.get('target', '').strip()
    if request.POST.get('confirm') != '1':
        messages.error(request, _("Подтвердите перенос галочкой."))
        return _back(source_login, target_login)

    source = find_user_by_login(source_login)
    target = find_user_by_login(target_login)
    if source is None or target is None:
        messages.error(request, _("Не выбран аккаунт."))
        return _back(source_login, target_login)

    snapshot = transfer_snapshot(source)
    result = {'source_id': source.pk, 'target_id': target.pk, 'snapshot': snapshot}
    try:
        summary = transfer_client_data(
            source, target, changed_by=request.user,
            deactivate_source=request.POST.get('deactivate_source') == '1',
        )
    except TransferError as e:
        messages.error(request, str(e))
        return _back(source_login, target_login)
    except ExecutionValidationError:
        result['error'] = _("Перенос отменён: нарушена целостность чеков — подробности в "
                            "журнале нарушений. Данные не изменены.")
        messages.error(request, result['error'])
    else:
        result['cell_conflicts'] = summary.cell_conflicts
        if summary.merged_pending:
            messages.info(request, _(
                "Ожидающие доставки чеки на одну дату и ПВЗ объединены: %(count)s — перепечатайте их."
            ) % {'count': summary.merged_pending})
        if summary.source_deactivated:
            messages.info(request, _("Аккаунт %(login)s деактивирован.") % {'login': source.username})
    request.session[RESULT_SESSION_KEY] = result
    return _back(source.username, target.username)
