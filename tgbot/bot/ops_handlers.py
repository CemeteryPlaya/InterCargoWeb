"""Кнопки владельца в Telegram: «Стоп» для исправления и решение по удержанной паузе."""
import logging

from aiogram import F, Router
from aiogram.types import CallbackQuery
from asgiref.sync import sync_to_async
from django.utils.translation import gettext as _

logger = logging.getLogger(__name__)

router = Router(name='ops')


def _parse_id(data):
    """Ровно «префикс:действие:<id>»; лишние сегменты — некорректный запрос."""
    parts = (data or '').split(':')
    if len(parts) != 3:
        return None
    try:
        return int(parts[2])
    except ValueError:
        return None


def _owner_chat_ids():
    from ops import alerts
    ids = {u.telegram_profile.telegram_chat_id for u in alerts.recipients()}
    return ids | set(alerts.extra_chat_ids())


def _owner_user_ids():
    from ops import alerts
    return {u.telegram_profile.telegram_chat_id for u in alerts.recipients()}


def _chat_id(callback):
    message = callback.message
    if message is not None and getattr(message, 'chat', None) is not None:
        return message.chat.id
    return callback.from_user.id if callback.from_user else None


def _stop(fix_id, by):
    from ops import fixes
    return fixes.stop(fix_id, by)


def _decide(pause_id, action, by):
    from ops import notifications_pause
    return notifications_pause.decide(pause_id, action, by)


@router.callback_query(F.data.startswith('opsfix:stop:'))
async def on_fix_stop(callback: CallbackQuery):
    fix_id = _parse_id(callback.data)
    if fix_id is None:
        await callback.answer(_("Некорректный запрос."), show_alert=True)
        return
    chat = _chat_id(callback)
    allowed = await sync_to_async(_owner_chat_ids)()
    if chat is None or chat not in allowed:
        await callback.answer(_("Нет доступа."), show_alert=True)
        return
    by = f'tg:{callback.from_user.id}' if callback.from_user else 'tg:?'
    ok, state = await sync_to_async(_stop)(fix_id, by)
    await callback.answer(_("Остановлено.") if ok else _("Не остановлено: %(s)s") % {'s': state})


@router.callback_query(F.data.startswith(('opsnotif:send:', 'opsnotif:drop:')))
async def on_pause_decide(callback: CallbackQuery):
    pause_id = _parse_id(callback.data)
    action = callback.data.split(':')[1]
    if pause_id is None:
        await callback.answer(_("Некорректный запрос."), show_alert=True)
        return
    user_id = callback.from_user.id if callback.from_user else None
    allowed = await sync_to_async(_owner_user_ids)()
    if user_id is None or user_id not in allowed:
        await callback.answer(_("Нет доступа."), show_alert=True)
        return
    ok, state = await sync_to_async(_decide)(pause_id, action, f'tg:{user_id}')
    await callback.answer(_("Готово.") if ok else _("Не применено: %(s)s") % {'s': state})
