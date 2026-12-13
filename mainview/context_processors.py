import logging

from django.conf import settings
from django.db import DatabaseError, transaction
from django.utils.translation import get_language, gettext_lazy as _
from register.models import PickupPoint

from mainview.holiday import BANNER_COLORS, CLOSE_COOKIE, is_safe_banner_link

logger = logging.getLogger(__name__)


def pickup_points(request):
    """Добавляет активные ПВЗ в контекст всех шаблонов (для footer)."""
    return {
        'footer_pickup_points': PickupPoint.objects.filter(
            is_active=True, show_in_footer=True, is_home_delivery=False
        )
    }


def app_version(request):
    """Добавляет версию приложения в контекст (для кеш-бастинга статических файлов)."""
    return {
        'APP_VERSION': getattr(settings, 'APP_VERSION', '1'),
    }


def current_language(request):
    return {'CURRENT_LANGUAGE': get_language() or 'ru'}


def role_management_access(request):
    """Флаг доступа к странице «Управление ролями».

    Только Главный администратор (is_superuser). Используется в шаблонах
    сайдбаров для показа ссылки.
    """
    user = getattr(request, 'user', None)
    return {'can_manage_users': bool(user and user.is_authenticated and user.is_superuser)}


# Служебные разделы кабинета, сгруппированные по назначению (путь посылки:
# приход → доставка → ПВЗ, затем клиенты, отчёты, администрирование).
# Единый источник для сайдбара (desktop) и плиток «Меню» (mobile).
# Пункт: (page_key, url_name, иконка, подпись, короткая подпись для плитки).
# page_key '@staff' — только user.is_staff, '@superuser' — только superuser,
# '@partner' — рабочий раздел посылок Di.Buyer (dibuyer.access.can_use_partner_workspace).
NAV_GROUPS = [
    (_('Приход и сортировка'), ('#dbeafe', '#2563eb'), [
        ('shipped_cn', 'shipped_cn', 'ri-flight-takeoff-line', _('Отправлено из Китая'), _('Из Китая')),
        ('goods_arrival', 'goods_arrival', 'ri-inbox-archive-line', _('Приход товаров'), _('Приход')),
        ('arrival_summary', 'arrival_summary', 'ri-file-list-3-line', _('Сводка прихода'), _('Сводка')),
        ('arrival_history', 'arrival_history', 'ri-archive-line', _('История приходов'), _('История приходов')),
        ('reschedule_arrival', 'reschedule_arrival', 'ri-calendar-line', _('Перенос прихода'), _('Перенос')),
        ('unidentified', 'unidentified', 'ri-question-mark', _('Неопознанные посылки'), _('Неопознанные')),
        ('update_tracks', 'update_tracks', 'ri-shield-user-line', _('Панель персонала'), _('Персонал')),
    ]),
    (_('Доставка'), ('#ffedd5', '#ea580c'), [
        ('print_documents', 'print_documents', 'ri-printer-line', _('Печать документов'), _('Печать')),
        ('delivery', 'delivery', 'ri-truck-line', _('Доставка'), _('Доставка')),
    ]),
    (_('Пункт выдачи'), ('#fee2e2', '#e53e3e'), [
        ('pp_acceptance', 'pp_acceptance', 'ri-inbox-archive-line', _('Приёмка товара'), _('Приёмка')),
        ('extradition', 'extradition', 'ri-mail-line', _('Выдача посылок'), _('Выдача')),
        ('warehouse', 'warehouse', 'ri-building-2-line', _('Склад ПВЗ'), _('Склад ПВЗ')),
        ('pp_extradition_history', 'pp_extradition_history', 'ri-file-history-line',
         _('История выдачи ПВЗ'), _('История ПВЗ')),
        ('attention_required', 'attention_required', 'ri-alarm-warning-line', _('Требует внимания'), _('Внимание')),
        ('@partner', 'dibuyer_payments', 'ri-hand-coin-line', _('Посылки партнёра'), _('Партнёр')),
    ]),
    (_('Клиенты'), ('#dcfce7', '#16a34a'), [
        ('confirm', 'confirm', 'ri-admin-fill', _('Подтверждение пользователей'), _('Подтв. польз.')),
        ('pickup_change_requests', 'pickup_change_requests', 'ri-exchange-line',
         _('Заявки на смену ПВЗ'), _('Смена ПВЗ')),
        ('blocks_management', 'blocks_management', 'ri-lock-unlock-line', _('Блокировки'), _('Блокировки')),
        ('support_inbox', 'support_inbox', 'ri-customer-service-2-line', _('Чаты поддержки'), _('Чаты поддержки')),
    ]),
    (_('Отчёты и рассылки'), ('#ede9fe', '#7c3aed'), [
        ('finance_summary', 'finance_summary', 'ri-money-dollar-circle-line', _('Финансовая сводка'), _('Финансы')),
        ('analytics_dashboard', 'analytics_dashboard', 'ri-line-chart-line', _('Аналитика сайта'), _('Аналитика')),
        ('news_management', 'news_manage', 'ri-newspaper-line', _('Управление новостями'), _('Новости')),
        ('notification_logs', 'notification_logs', 'ri-notification-3-line', _('Логи Уведомлений'), _('Логи увед.')),
        ('notification_mutes', 'notification_mutes', 'ri-notification-off-line',
         _('Настройка уведомлений'), _('Откл. увед.')),
    ]),
    (_('Администрирование'), ('#f1f5f9', '#475569'), [
        ('service', 'service', 'ri-tools-line', _('Сервис'), _('Сервис')),
        ('@superuser', 'role_management', 'ri-shield-keyhole-line', _('Управление ролями'), _('Роли')),
        ('@staff', 'admin:index', 'ri-admin-line', _('Панель администратора'), _('Админ')),
    ]),
]


# Рабочие экраны сотрудников (url-имена): пункты служебного меню, кроме админки Django,
# и их дочерние страницы. На них праздничная тема — только при `show_staff_pages`.
STAFF_PAGE_URL_NAMES = frozenset(
    item[1] for _title, _colors, items in NAV_GROUPS for item in items if item[1] != 'admin:index'
) | frozenset({
    'goods_arrival_session', 'goods_arrival_history', 'warehouse_inventory', 'warehouse_reassign',
    'inventory_session_view', 'pp_acceptance_detail', 'service_client_transfer', 'role_edit',
    'bulk_job_page', 'news_post_create', 'news_post_edit', 'arrival_history_months',
    'arrival_history_days', 'arrival_history_day_detail',
})

def _holiday_image_url(choice, image):
    """URL своей картинки — только при выборе «Своя картинка» и заполненном поле."""
    if choice != 'custom' or not image:
        return None
    return image.url


def _build_holiday(request):
    """Праздничная тема для этого запроса: {'decor': {...}, 'banner': {...} | None} или None."""
    from mainview.models import HolidayTheme
    try:
        # Своя точка сохранения: ошибка чтения не ломает внешнюю транзакцию запроса.
        with transaction.atomic():
            theme = HolidayTheme.active()
    except DatabaseError:
        logger.warning('Праздничная тема: не удалось прочитать из базы', exc_info=True)
        return None
    if theme is None:
        return None

    # Кому показывать решает страница, а не роль: сотрудник на клиентской странице — как клиент.
    user = getattr(request, 'user', None)
    if user is None or not user.is_authenticated:
        shown = theme.show_guests
    elif getattr(getattr(request, 'resolver_match', None), 'url_name', None) in STAFF_PAGE_URL_NAMES:
        shown = theme.show_staff_pages
    else:
        shown = theme.show_clients
    if not shown:
        return None

    # ru/kk/en, остальное → ru: список языков темы — в одном месте (модель).
    lang = HolidayTheme._lang_code(get_language())

    decor = {
        'effect': theme.effect,
        'density': theme.density,
        'garland': theme.garland,
        'drift': theme.drift,
        'wreaths': theme.wreaths,
        'logo': theme.logo_decor,
        'effectImage': _holiday_image_url(theme.effect, theme.effect_image),
        'logoImage': _holiday_image_url(theme.logo_decor, theme.logo_image),
        'mediaUrl': settings.MEDIA_URL,
    }

    banner = None
    key = theme.banner_close_key
    text = theme.banner_text_for(lang) if theme.banner_enabled else ''
    if text.strip() and request.COOKIES.get(CLOSE_COOKIE) != key:
        bg, fg = BANNER_COLORS.get(theme.banner_color, BANNER_COLORS['red'])
        banner = {
            'text': text,
            # Ссылка проверяется ещё раз: тему могли сохранить в обход clean().
            'link': theme.banner_link if is_safe_banner_link(theme.banner_link) else '',
            'link_text': theme.banner_link_text_for(lang),
            'bg': bg,
            'fg': fg,
            'key': key,
        }
    return {'decor': decor, 'banner': banner}


def holiday_theme(request):
    """`HOLIDAY` — праздничная тема запроса (см. `_build_holiday`).

    Ленивая: шаблон вызывает функцию при обращении; база читается один раз за запрос
    и только там, где шаблон её спросил (результат запоминается, вместе с None).
    """
    cache = []

    def holiday():
        if not cache:
            cache.append(_build_holiday(request))
        return cache[0]

    return {'HOLIDAY': holiday}


def build_nav_groups(user, pages):
    """Группы служебного меню, доступные пользователю (пустые группы скрыты)."""
    from django.urls import reverse
    groups = []
    for title, (bg, fg), items in NAV_GROUPS:
        visible = []
        for key, url_name, icon, label, short in items:
            if key == '@staff':
                allowed = user.is_staff
            elif key == '@superuser':
                allowed = user.is_superuser
            elif key == '@partner':
                from dibuyer.access import can_use_partner_workspace
                allowed = can_use_partner_workspace(user)
            else:
                allowed = key in pages
            if allowed:
                visible.append({'key': key, 'url': reverse(url_name), 'icon': icon,
                                'label': label, 'short': short})
        if visible:
            groups.append({'title': title, 'bg': bg, 'fg': fg, 'items': visible})
    return groups


def nav_access(request):
    """Набор page_key, доступных пользователю, и группы служебного меню.

    В шаблонах: {% if 'attention_required' in nav_pages %}...{% endif %};
    меню — {% for group in nav_groups %} (см. NAV_GROUPS).
    """
    user = getattr(request, 'user', None)
    if not user or not user.is_authenticated:
        return {'nav_pages': set(), 'nav_groups': []}
    # Импорт тут, чтобы избежать циклов на стадии загрузки Django.
    from myprofile.permissions import allowed_pages
    pages = allowed_pages(user)
    return {'nav_pages': pages, 'nav_groups': build_nav_groups(user, pages)}


# Разделы «Покупателям» (футер, мобильное меню, боковая навигация страниц
# info_page). Порядок = порядок вывода. Тексты страниц — в
# mainview/templates/info/<slug>.<lang>.html.
INFO_PAGES = [
    ('about', _('О компании')),
    ('contacts', _('Контакты и реквизиты')),
    ('services', _('Услуги и тарифы')),
    ('payment', _('Оплата и безопасность')),
    ('delivery', _('Доставка')),
    ('returns', _('Отмена и возврат')),
    ('offer', _('Публичная оферта')),
    ('privacy', _('Политика конфиденциальности')),
    ('personal-data', _('Согласие на обработку персональных данных')),
]


def company_info(request):
    """Реквизиты компании, список инфо-страниц и флаги эквайринга для шаблонов."""
    from payments import providers
    card_providers = providers.enabled_providers()
    return {
        'COMPANY': settings.COMPANY_INFO,
        'INFO_PAGES': INFO_PAGES,
        'EPAY_ENABLED': settings.EPAY_ENABLED,
        # Логотипы карт — только системы, доступные через описанных провайдеров.
        'CARD_BRANDS': providers.public_card_brands(),
        # Онлайн-оплата картой: включённые провайдеры (выбор в «Чеках») и
        # провайдеры, описанные на сайте (оферта, «Оплата», логотипы).
        'CARD_PAYMENT_ENABLED': bool(card_providers),
        'CARD_PROVIDERS': card_providers,
        'PAYMENT_PROVIDERS': providers.public_codes(),
        'FREEDOM_LEGAL_NAME': getattr(settings, 'FREEDOM_LEGAL_NAME', ''),
        'EDUCATION_VIDEOS': _education_videos(request),
    }


def _education_videos(request):
    """Ссылки на видеоуроки. Закрытый Telegram-канал (t.me/c/…) — платный
    контент для клиентов: гостю (и проверяющему банка) кнопка не показывается,
    чтобы на публичных страницах не было ссылок на недоступные ресурсы."""
    user = getattr(request, 'user', None)
    if user is not None and user.is_authenticated:
        return settings.EDUCATION_VIDEOS
    return {key: ('' if '//t.me/c/' in url else url)
            for key, url in settings.EDUCATION_VIDEOS.items()}


def seo(request):
    """Основной домен сайта и канонический URL текущей страницы (без query-string).

    Канонический URL всегда на CANONICAL_SITE_URL — так дубль www.cargointer.kz и
    варианты с ?параметрами склеиваются поисковиками в одну страницу.
    """
    site = settings.CANONICAL_SITE_URL
    return {'SITE_URL': site, 'CANONICAL_URL': f'{site}{request.path}'}
