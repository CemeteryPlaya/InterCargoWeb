"""SEO: robots.txt, sitemap.xml, title/description страниц и JSON-LD организации.

Тексты title/description лежат здесь словарём по языкам (ru/kk/en), а не в .po:
это поисковые сниппеты, их правят целиком под ключевые запросы
(«карго из Китая Тараз» и т.п.), а не переводят построчно.
"""
import json

from django.conf import settings
from django.contrib.sitemaps import Sitemap
from django.http import HttpResponse
from django.templatetags.static import static
from django.urls import reverse
from django.utils.translation import get_language
from django.views.decorators.cache import cache_control
from django.views.decorators.http import require_GET

# ---------------------------------------------------------------- robots.txt

# Служебные разделы: кабинет, админка, переводы, API, оплаты, переключатель языка.
ROBOTS_DISALLOW = [
    '/admin/',
    '/rosetta/',
    '/profile/',
    '/analytics/',
    '/support/',
    '/payments/',
    '/i18n/',
    '/dibuyer/',
    '/news/manage/',
    '/register/confirm/',
    '/register/email-verify/',
    '/register/password-reset/',
    '/register/success/',
]


@require_GET
@cache_control(max_age=86400, public=True)
def robots_txt(request):
    lines = ['User-agent: *']
    lines += [f'Disallow: {path}' for path in ROBOTS_DISALLOW]
    lines += ['', f'Sitemap: {settings.CANONICAL_SITE_URL}/sitemap.xml', '']
    return HttpResponse('\n'.join(lines), content_type='text/plain; charset=utf-8')


# --------------------------------------------------------------- sitemap.xml

class _CanonicalDomainSitemap(Sitemap):
    """Всегда отдаёт ссылки на основной домен (не на www и не на хост запроса)."""
    protocol = 'https'

    def get_domain(self, site=None):
        return settings.CANONICAL_SITE_URL.split('://', 1)[-1]


class StaticViewSitemap(_CanonicalDomainSitemap):
    changefreq = 'weekly'

    _priorities = {'home': 1.0, 'education': 0.6, 'news_list': 0.5}

    def items(self):
        return list(self._priorities)

    def location(self, item):
        return reverse(item)

    def priority(self, item):
        return self._priorities[item]


# Юридические страницы (оферта, политика, согласие) в sitemap не кладём:
# они нужны банку-эквайеру, но для поиска это неуникальный «шум».
SITEMAP_INFO_SLUGS = ['services', 'delivery', 'contacts', 'about', 'payment', 'returns']


class InfoPageSitemap(_CanonicalDomainSitemap):
    changefreq = 'monthly'
    priority = 0.7

    def items(self):
        return SITEMAP_INFO_SLUGS

    def location(self, item):
        return reverse('info_page', args=[item])


class NewsSitemap(_CanonicalDomainSitemap):
    changefreq = 'monthly'
    priority = 0.5

    def items(self):
        from news.models import NewsPost
        return NewsPost.published.filter(auth_only=False).order_by('-published_at')

    def location(self, post):
        return reverse('news_detail', args=[post.pk])

    def lastmod(self, post):
        return post.updated_at


SITEMAPS = {
    'static': StaticViewSitemap,
    'info': InfoPageSitemap,
    'news': NewsSitemap,
}


# ------------------------------------------------------ title / description

_SEO_TEXTS = {
    'home': {
        'ru': ('Карго из Китая в Тараз — {price} ₸/кг, 8–12 дней | Inter Cargo',
               'Inter Cargo — карго-доставка посылок и грузов из Китая в Тараз. '
               'Тариф {price} ₸/кг, в среднем 8–12 дней со склада в Китае. '
               'Онлайн-калькулятор, отслеживание трек-кодов, пункты выдачи в Таразе.'),
        'kk': ('Қытайдан Таразға карго — {price} ₸/кг, 8–12 күн | Inter Cargo',
               'Inter Cargo — Қытайдан Таразға сәлемдемелер мен жүктерді карго арқылы жеткізу. '
               'Тариф {price} ₸/кг, Қытайдағы қоймадан орта есеппен 8–12 күн. '
               'Онлайн-калькулятор, трек-кодтарды бақылау, Тараздағы беру пункттері.'),
        'en': ('Cargo from China to Taraz — {price} ₸/kg, 8–12 days | Inter Cargo',
               'Inter Cargo delivers parcels and cargo from China to Taraz, Kazakhstan. '
               '{price} ₸/kg, 8–12 days on average from our warehouse in China. '
               'Price calculator, track-code tracking, pickup points in Taraz.'),
    },
    'education': {
        'ru': ('Как заказать из Китая через карго — инструкция | Inter Cargo',
               'Пошаговые инструкции Inter Cargo: регистрация на сайте, оформление заказа '
               'на китайских площадках с адресом нашего склада и отслеживание посылки до Тараза.'),
        'kk': ('Қытайдан карго арқылы қалай тапсырыс беру керек — нұсқаулық | Inter Cargo',
               'Inter Cargo нұсқаулықтары: сайтта тіркелу, қытай алаңдарында біздің қойма '
               'мекенжайымен тапсырыс беру және сәлемдемені Таразға дейін бақылау.'),
        'en': ('How to order from China via cargo — guide | Inter Cargo',
               'Step-by-step Inter Cargo guides: sign up, order on Chinese marketplaces using our '
               'warehouse address and track your parcel all the way to Taraz.'),
    },
    'news': {
        'ru': ('Новости Inter Cargo — карго из Китая в Тараз',
               'Новости и объявления Inter Cargo: графики отправок из Китая, изменения тарифов, '
               'работа пунктов выдачи в Таразе.'),
        'kk': ('Inter Cargo жаңалықтары — Қытайдан Таразға карго',
               'Inter Cargo жаңалықтары мен хабарландырулары: Қытайдан жөнелту кестесі, '
               'тарифтердің өзгеруі, Тараздағы беру пункттерінің жұмысы.'),
        'en': ('Inter Cargo news — cargo from China to Taraz',
               'Inter Cargo news and announcements: shipping schedules from China, rate changes '
               'and pickup point updates in Taraz.'),
    },
    'info_services': {
        'ru': ('Услуги и тарифы — карго из Китая в Тараз | Inter Cargo',
               'Услуги и тарифы Inter Cargo: доставка посылок из Китая в Тараз по {price} ₸/кг. '
               'Сроки, условия и стоимость услуг.'),
    },
    'info_delivery': {
        'ru': ('Доставка из Китая в Тараз: сроки и пункты выдачи | Inter Cargo',
               'Как Inter Cargo доставляет посылки из Китая: сроки, пункты выдачи в Таразе '
               'и способы получения.'),
    },
    'info_contacts': {
        'ru': ('Контакты Inter Cargo — карго в Таразе',
               'Контакты Inter Cargo в Таразе: телефоны, WhatsApp, Telegram, адрес и реквизиты. '
               'Поддержка 09:00–21:00.'),
    },
    'info_about': {
        'ru': ('О компании Inter Cargo — карго из Китая в Тараз',
               'Inter Cargo — карго-компания из Тараза: доставка посылок и грузов из Китая '
               'в Казахстан по {price} ₸/кг.'),
    },
}

_GENERIC_DESCRIPTION = {
    'ru': 'Inter Cargo — карго-доставка из Китая в Тараз, {price} ₸/кг.',
    'kk': 'Inter Cargo — Қытайдан Таразға карго жеткізу, {price} ₸/кг.',
    'en': 'Inter Cargo — cargo delivery from China to Taraz, {price} ₸/kg.',
}


def _lang():
    lang = (get_language() or 'ru')[:2]
    return lang if lang in ('ru', 'kk', 'en') else 'ru'


def format_price(price):
    """1859 -> '1 859' (ru/kk) или '1,859' (en)."""
    try:
        value = f'{int(price):,}'
    except (TypeError, ValueError):
        return str(price)
    return value if _lang() == 'en' else value.replace(',', ' ')


def page_seo(key, price=None, fallback_title=None):
    """seo_title/seo_description для страницы на текущем языке.

    Нет текста на этом языке — берётся fallback_title (заголовок страницы)
    и общее описание; нет и его — русский текст.
    """
    if price is None:
        from myprofile.views.utils import get_global_price_per_kg
        price = get_global_price_per_kg()
    lang = _lang()
    texts = _SEO_TEXTS.get(key, {})
    if lang in texts:
        title, description = texts[lang]
    elif fallback_title:
        title, description = f'{fallback_title} — Inter Cargo', _GENERIC_DESCRIPTION[lang]
    elif 'ru' in texts:
        title, description = texts['ru']
    else:
        title, description = 'Inter Cargo', _GENERIC_DESCRIPTION[lang]
    fmt = {'price': format_price(price)}
    return {'seo_title': title.format(**fmt), 'seo_description': description.format(**fmt)}


# -------------------------------------------------------------------- JSON-LD

def _dump_ld(data):
    """JSON для <script type="application/ld+json">, безопасный для вставки в HTML."""
    raw = json.dumps(data, ensure_ascii=False)
    return raw.replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')


def local_business_ld(price):
    """Разметка schema.org LocalBusiness для главной (адрес, телефоны, тариф)."""
    company = settings.COMPANY_INFO
    site = settings.CANONICAL_SITE_URL
    data = {
        '@context': 'https://schema.org',
        '@type': 'LocalBusiness',
        '@id': f'{site}/#organization',
        'name': company['brand'],
        'legalName': company['legal_name'],
        'description': 'Карго-доставка посылок и грузов из Китая в Тараз (Казахстан).',
        'url': f'{site}/',
        'logo': f'{site}{static("images/logo512.png")}',
        'image': f'{site}{static("images/hero.jpg")}',
        'telephone': company['phone_support'],
        'email': company['email'],
        'address': {
            '@type': 'PostalAddress',
            'streetAddress': company['actual_address'],
            'addressLocality': company['city'],
            'addressRegion': 'Жамбылская область',
            'addressCountry': 'KZ',
        },
        'areaServed': {'@type': 'City', 'name': company['city']},
        'contactPoint': [
            {'@type': 'ContactPoint', 'telephone': company['phone_support'],
             'contactType': 'customer service', 'availableLanguage': ['ru', 'kk']},
        ],
        'sameAs': [
            'https://www.instagram.com/inter_cargo_trz/',
            'https://t.me/inter_cargo',
        ],
        'makesOffer': {
            '@type': 'Offer',
            'name': 'Доставка из Китая в Тараз',
            'priceSpecification': {
                '@type': 'UnitPriceSpecification',
                'price': str(int(price)) if price is not None else None,
                'priceCurrency': 'KZT',
                'unitCode': 'KGM',
            },
        },
    }
    if data['makesOffer']['priceSpecification']['price'] is None:
        del data['makesOffer']
    return _dump_ld(data)
