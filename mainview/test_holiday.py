"""Праздничные темы: модель, проверки, начальная тема (Task 1), админка (Task 2),
контекст-процессор, плашка и метки в шаблонах (Task 3)."""
import io
import json
import os
import re
import tempfile
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, IntegrityError, connection, connections, transaction
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse
from django.utils import translation
from PIL import Image

from mainview.apps import seed_holiday_themes
from mainview.context_processors import NAV_GROUPS, STAFF_PAGE_URL_NAMES, holiday_theme
from mainview.holiday import CLOSE_COOKIE, NEW_YEAR_DEFAULTS, is_safe_banner_link, validate_banner_link
from mainview.models import HolidayTheme

CONFLICT = 'Сейчас включена тема «A». Сначала отключите её.'
SINGLE = 'Одновременно может быть включена только одна праздничная тема.'


def use_temp_media(test):
    """Временный MEDIA_ROOT на время теста (его же вызывают тесты с картинками в Tasks 2–3)."""
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    ov = override_settings(MEDIA_ROOT=tmp.name)
    ov.enable()
    test.addCleanup(ov.disable)


class HolidayThemeModelTests(TestCase):
    def setUp(self):
        HolidayTheme.objects.all().delete()

    def test_second_active_rejected_single_error_on_is_active(self):
        HolidayTheme.objects.create(name='A', is_active=True)
        with self.assertRaises(ValidationError) as cm:
            HolidayTheme(name='B', is_active=True).full_clean()
        # сообщения ограничения рядом нет — только одно, на поле is_active
        self.assertEqual(cm.exception.message_dict, {'is_active': [CONFLICT]})

    def test_db_constraint_raises_integrity_error(self):
        HolidayTheme.objects.create(name='A', is_active=True)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                HolidayTheme.objects.create(name='B', is_active=True)

    def test_constraint_message_in_validate_constraints(self):
        HolidayTheme.objects.create(name='A', is_active=True)
        b = HolidayTheme(name='B', is_active=True)
        with self.assertRaises(ValidationError) as cm:
            b.validate_constraints()
        self.assertIn(SINGLE, cm.exception.messages)

    def test_enable_after_disabling_first(self):
        a = HolidayTheme.objects.create(name='A', is_active=True)
        a.is_active = False
        a.save()
        b = HolidayTheme(name='B', is_active=True)
        b.full_clean()
        b.save()
        self.assertEqual(HolidayTheme.active(), b)

    def test_resave_active_theme_is_ok(self):
        a = HolidayTheme.objects.create(name='A', is_active=True)
        a.full_clean()  # без ошибок: своя строка не считается конфликтом

    def test_active_none_when_nothing_enabled(self):
        HolidayTheme.objects.create(name='A')
        self.assertIsNone(HolidayTheme.active())

    def test_custom_effect_without_image_is_non_field(self):
        with self.assertRaises(ValidationError) as cm:
            HolidayTheme(name='C', effect='custom').full_clean()
        self.assertEqual(cm.exception.message_dict,
                         {'__all__': ['Для эффекта «Своя картинка» загрузите картинку.']})

    def test_custom_logo_without_image_is_non_field(self):
        with self.assertRaises(ValidationError) as cm:
            HolidayTheme(name='C', logo_decor='custom').full_clean()
        self.assertEqual(cm.exception.message_dict,
                         {'__all__': ['Для украшения логотипа «Своя картинка» загрузите картинку.']})

    def test_banner_enabled_without_ru_text_is_non_field(self):
        with self.assertRaises(ValidationError) as cm:
            HolidayTheme(name='C', banner_enabled=True, banner_text_kk='Сәлем').full_clean()
        self.assertEqual(cm.exception.message_dict,
                         {'__all__': ['Чтобы показать плашку, заполните текст плашки на русском.']})

    def test_banner_text_fallback(self):
        t = HolidayTheme(name='C', banner_text_ru='Привет', banner_text_kk='', banner_text_en='Hi')
        self.assertEqual(t.banner_text_for('kk'), 'Привет')
        self.assertEqual(t.banner_text_for('en'), 'Hi')
        self.assertEqual(t.banner_text_for('ru'), 'Привет')

    def test_banner_link_text_fallback(self):
        t = HolidayTheme(name='C', banner_link_text_ru='Контакты', banner_link_text_en='')
        self.assertEqual(t.banner_link_text_for('en'), 'Контакты')
        t.banner_link_text_kk = 'Байланыстар'
        self.assertEqual(t.banner_link_text_for('kk'), 'Байланыстар')
        empty = HolidayTheme(name='D')
        with translation.override('ru'):
            self.assertEqual(empty.banner_link_text_for('ru'), 'Подробнее')

    def test_close_key_format(self):
        t = HolidayTheme.objects.create(name='A')
        self.assertEqual(t.banner_close_key, f'{t.pk}-{int(t.updated_at.timestamp())}')

    def test_close_key_empty_for_unsaved(self):
        self.assertEqual(HolidayTheme(name='U').banner_close_key, '')

    def test_banner_whitespace_ru_text_is_non_field(self):
        with self.assertRaises(ValidationError) as cm:
            HolidayTheme(name='C', banner_enabled=True, banner_text_ru='   ').full_clean()
        self.assertEqual(cm.exception.message_dict,
                         {'__all__': ['Чтобы показать плашку, заполните текст плашки на русском.']})

    def test_active_is_one_query(self):
        HolidayTheme.objects.create(name='A', is_active=True)
        with self.assertNumQueries(1):
            self.assertEqual(HolidayTheme.active().name, 'A')


class BannerLinkTests(SimpleTestCase):
    def test_rejected(self):
        for bad in ['//evil.example', '/\\evil.example', '/\t/evil.example',
                    'javascript:alert(1)', 'http://x', '/a\n']:
            with self.subTest(bad=bad):
                self.assertFalse(is_safe_banner_link(bad))
                with self.assertRaises(ValidationError):
                    validate_banner_link(bad)

    def test_accepted(self):
        for good in ['/info/contacts/', 'https://x.kz/a']:
            with self.subTest(good=good):
                self.assertTrue(is_safe_banner_link(good))
                validate_banner_link(good)
        self.assertFalse(is_safe_banner_link(''))
        validate_banner_link('')  # пусто — без ошибки


class HolidayImageTests(TestCase):
    def setUp(self):
        HolidayTheme.objects.all().delete()
        use_temp_media(self)

    @staticmethod
    def _img(fmt, size, name, noise=False):
        mode = 'RGB' if fmt == 'JPEG' else 'RGBA'
        if noise:
            img = Image.frombytes(mode, size, os.urandom(size[0] * size[1] * len(mode)))
        else:
            img = Image.new(mode, size, (255, 0, 0) if mode == 'RGB' else (255, 0, 0, 255))
        buf = io.BytesIO()
        img.save(buf, format=fmt)
        return SimpleUploadedFile(name, buf.getvalue())

    def _errors(self, **kwargs):
        with self.assertRaises(ValidationError) as cm:
            HolidayTheme(name='I', **kwargs).full_clean()
        return cm.exception.message_dict

    def test_svg_rejected(self):
        svg = SimpleUploadedFile('a.svg', b'<svg xmlns="http://www.w3.org/2000/svg"/>')
        errors = self._errors(effect='custom', effect_image=svg)
        self.assertIn('effect_image', errors)

    def test_png_over_300kb_rejected(self):
        big = self._img('PNG', (512, 512), 'a.png', noise=True)
        self.assertGreater(big.size, 300 * 1024)
        errors = self._errors(effect='custom', effect_image=big)
        self.assertIn('Файл больше 300 КБ.', errors['effect_image'])

    def test_png_over_512px_rejected(self):
        errors = self._errors(logo_decor='custom', logo_image=self._img('PNG', (513, 1), 'a.png'))
        self.assertIn('Картинка больше 512×512 пикселей.', errors['logo_image'])

    def test_png_name_with_other_format_rejected(self):
        errors = self._errors(effect='custom', effect_image=self._img('JPEG', (4, 4), 'a.png'))
        self.assertIn('Только PNG или WebP.', errors['effect_image'])

    def test_png_and_webp_accepted(self):
        HolidayTheme(name='P', effect='custom',
                     effect_image=self._img('PNG', (1, 1), 'a.png')).full_clean()
        HolidayTheme(name='W', effect='custom',
                     effect_image=self._img('WEBP', (1, 1), 'a.webp')).full_clean()

    def test_saved_image_passes_on_resave(self):
        # повторное сохранение темы (админка): валидатор получает уже сохранённый FieldFile
        HolidayTheme.objects.create(name='S', effect='custom',
                                    effect_image=self._img('PNG', (2, 2), 'a.png'))
        t = HolidayTheme.objects.get(name='S')
        self.assertTrue(t.effect_image.name.startswith('holiday/'))
        t.full_clean()
        self.assertTrue(t.effect_image.closed)  # файл за собой закрыли

    def test_saved_image_missing_on_disk_is_validation_error(self):
        # файл темы пропал из MEDIA_ROOT: повторное сохранение — ошибка проверки, не 500
        HolidayTheme.objects.create(name='M', effect='custom',
                                    effect_image=self._img('PNG', (2, 2), 'a.png'))
        t = HolidayTheme.objects.get(name='M')
        t.effect_image.storage.delete(t.effect_image.name)
        with self.assertRaises(ValidationError) as cm:
            t.full_clean()
        self.assertEqual(cm.exception.message_dict['effect_image'],
                         ['Файл картинки не найден. Загрузите его заново или очистите поле.'])


NEW_YEAR_TEXTS = (
    '31 декабря работаем до 15:00, 1–2 января — выходные. С наступающим!',
    '31 желтоқсанда 15:00-ге дейін жұмыс істейміз, 1–2 қаңтар — демалыс күндері. Жаңа жылыңызбен!',
    'On December 31 we work until 15:00; January 1–2 are days off. Happy New Year!',
    'Контакты', 'Байланыстар', 'Contacts',
)


class HolidaySeedTests(TestCase):
    def setUp(self):
        HolidayTheme.objects.all().delete()

    def test_seed_creates_new_year_on_empty_table(self):
        seed_holiday_themes(sender=None, using='default')
        t = HolidayTheme.objects.get()
        self.assertEqual(
            (t.name, t.is_active, t.banner_enabled, t.effect, t.density, t.garland, t.drift, t.wreaths,
             t.logo_decor, t.banner_color, t.banner_link, t.show_guests, t.show_clients, t.show_staff_pages),
            ('Новый год', False, False, 'snow', 'mid', True, True, True, 'hat', 'red', '/info/contacts/',
             True, True, False))
        self.assertEqual(
            (t.banner_text_ru, t.banner_text_kk, t.banner_text_en,
             t.banner_link_text_ru, t.banner_link_text_kk, t.banner_link_text_en),
            NEW_YEAR_TEXTS)

    def test_seed_skips_when_renamed_theme_exists(self):
        HolidayTheme.objects.create(name='Новый год 2027', effect='none')
        seed_holiday_themes(sender=None, using='default')
        self.assertEqual(list(HolidayTheme.objects.values_list('name', 'effect')),
                         [('Новый год 2027', 'none')])

    def test_seed_skips_when_only_other_theme_exists(self):
        HolidayTheme.objects.create(name='Наурыз')
        seed_holiday_themes(sender=None, using='default')
        self.assertEqual(HolidayTheme.objects.count(), 1)
        self.assertEqual(HolidayTheme.objects.get().name, 'Наурыз')

    def test_seed_without_table_exits_silently(self):
        with mock.patch.object(connections['default'].introspection, 'table_names', return_value=[]):
            seed_holiday_themes(sender=None, using='default')
        self.assertEqual(HolidayTheme.objects.count(), 0)

    def test_seed_database_error_is_logged(self):
        with mock.patch.object(HolidayTheme, 'save', side_effect=DatabaseError('boom')), \
                self.assertLogs('mainview.apps', 'WARNING'):
            seed_holiday_themes(sender=None, using='default')
        self.assertEqual(HolidayTheme.objects.count(), 0)


class HolidaySeedWiringTests(TestCase):
    def test_post_migrate_seeded_test_db(self):
        self.assertTrue(HolidayTheme.objects.filter(name='Новый год', is_active=False).exists())


class HolidayThemeAdminTests(TestCase):
    def setUp(self):
        from django.contrib.auth import get_user_model
        self.User = get_user_model()
        HolidayTheme.objects.all().delete()
        self.su = self.User.objects.create_superuser('holiday_su', 'su@example.com', 'x')
        self.client.force_login(self.su)
        self.a = HolidayTheme.objects.create(name='A')
        self.b = HolidayTheme.objects.create(name='B')
        self.url = reverse('admin:mainview_holidaytheme_changelist')

    def _list_post(self, rows):
        data = {
            'form-TOTAL_FORMS': str(len(rows)),
            'form-INITIAL_FORMS': str(len(rows)),
            'form-MIN_NUM_FORMS': '0',
            'form-MAX_NUM_FORMS': '1000',
            '_save': 'Save',
        }
        for i, (theme, checked) in enumerate(rows):
            data[f'form-{i}-id'] = str(theme.pk)
            if checked:
                data[f'form-{i}-is_active'] = 'on'
        return self.client.post(self.url, data)

    def _active_names(self):
        return set(HolidayTheme.objects.filter(is_active=True).values_list('name', flat=True))

    def test_superuser_changelist_200(self):
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_admin_groups_get_403(self):
        from myprofile.permissions import ensure_admin_groups
        full, ro = ensure_admin_groups()
        for i, g in enumerate((full, ro)):
            u = self.User.objects.create_user(f'grp_user_{i}', password='x', is_staff=True)
            u.groups.add(g)
            self.client.force_login(u)
            # «Forbidden (Permission denied)» в django.request — ожидаемо, не в вывод
            with self.assertLogs('django.request', 'WARNING'):
                self.assertEqual(self.client.get(self.url).status_code, 403)
            for name, args in (('add', []), ('change', [self.b.pk])):
                url = reverse(f'admin:mainview_holidaytheme_{name}', args=args)
                with self.assertLogs('django.request', 'WARNING'):
                    self.assertEqual(self.client.get(url).status_code, 403)
            if g is full:
                self.assertNotContains(self.client.get(reverse('admin:index')), 'holidaytheme')

    def test_change_form_second_active_shows_single_error(self):
        from django.forms.models import model_to_dict
        self.a.is_active = True
        self.a.save()
        data = {k: v for k, v in model_to_dict(self.b).items()
                if k not in ('id', 'effect_image', 'logo_image') and v is not None}
        data['is_active'] = 'on'
        # выключенные флажки в POST не передаются
        data = {k: v for k, v in data.items() if v is not False}
        r = self.client.post(reverse('admin:mainview_holidaytheme_change', args=[self.b.pk]), data)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, CONFLICT)
        self.assertNotContains(r, SINGLE)
        self.b.refresh_from_db()
        self.assertFalse(self.b.is_active)

    def test_list_two_checked_rejected_with_constraint_message(self):
        r = self._list_post([(self.a, True), (self.b, True)])
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, SINGLE)
        self.assertEqual(self._active_names(), set())

    def test_list_two_checked_with_db_active_names_it(self):
        self.a.is_active = True
        self.a.save()
        r = self._list_post([(self.a, True), (self.b, True)])
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, CONFLICT)
        self.assertEqual(self._active_names(), {'A'})

    def test_list_switch_a_to_b_in_one_save_rejected(self):
        self.a.is_active = True
        self.a.save()
        r = self._list_post([(self.a, False), (self.b, True)])
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, CONFLICT)
        self.assertEqual(self._active_names(), {'A'})

    def test_list_row_errors_on_absent_fields_do_not_500(self):
        c = HolidayTheme.objects.create(name='C', effect='custom', banner_enabled=True,
                                        banner_text_ru='')
        r = self._list_post([(c, True)])
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'Для эффекта «Своя картинка» загрузите картинку.')
        c.refresh_from_db()
        self.assertFalse(c.is_active)

    def test_list_disable_only_saves(self):
        self.a.is_active = True
        self.a.save()
        r = self._list_post([(self.a, False)])
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self._active_names(), set())

    def test_change_form_shows_image_preview(self):
        use_temp_media(self)
        buf = io.BytesIO()
        Image.new('RGBA', (1, 1), (255, 0, 0, 255)).save(buf, format='PNG')
        t = HolidayTheme(name='P', effect='custom')
        t.effect_image.save('p.png', SimpleUploadedFile('p.png', buf.getvalue()), save=False)
        t.save()
        r = self.client.get(reverse('admin:mainview_holidaytheme_change', args=[t.pk]))
        self.assertContains(r, '<img src="/media/holiday/')


# ---------------------------------------------------------------------------
# Task 3: контекст-процессор, рабочие экраны, шаблоны плашки и темы
# ---------------------------------------------------------------------------

DECOR_KEYS = {'effect', 'density', 'garland', 'drift', 'wreaths', 'logo', 'effectImage', 'logoImage', 'mediaUrl'}


def H(request):
    return holiday_theme(request)['HOLIDAY']()


def _png(name='a.png'):
    buf = io.BytesIO()
    Image.new('RGBA', (2, 2), (255, 0, 0, 255)).save(buf, format='PNG')
    return SimpleUploadedFile(name, buf.getvalue())


class HolidayContextProcessorTests(TestCase):
    def setUp(self):
        from django.contrib.auth import get_user_model
        HolidayTheme.objects.all().delete()
        self.theme = HolidayTheme.objects.create(**NEW_YEAR_DEFAULTS, is_active=True)
        self.user = get_user_model().objects.create_user('holiday_client', password='x')
        self.rf = RequestFactory()

    def _req(self, user=None, url_name=None, cookie=None, path='/'):
        request = self.rf.get(path)
        request.user = user if user is not None else AnonymousUser()
        if url_name is not None:
            request.resolver_match = SimpleNamespace(url_name=url_name)
        if cookie is not None:
            request.COOKIES[CLOSE_COOKIE] = cookie
        return request

    def _update(self, **kwargs):
        HolidayTheme.objects.filter(pk=self.theme.pk).update(**kwargs)
        self.theme.refresh_from_db()

    def test_no_active_theme_is_none(self):
        self._update(is_active=False)
        self.assertIsNone(H(self._req()))

    def test_guest_uses_show_guests(self):
        self.assertIsInstance(H(self._req(url_name='home')), dict)
        self._update(show_guests=False)
        self.assertIsNone(H(self._req(url_name='home')))

    def test_client_page_uses_show_clients(self):
        self.assertIsInstance(H(self._req(self.user, 'track_codes')), dict)
        self._update(show_clients=False)
        self.assertIsNone(H(self._req(self.user, 'track_codes')))

    def test_staff_page_uses_show_staff_pages(self):
        self.assertIsNone(H(self._req(self.user, 'goods_arrival')))
        self._update(show_staff_pages=True)
        self.assertIsInstance(H(self._req(self.user, 'goods_arrival')), dict)

    def test_staff_user_on_client_page_sees_theme(self):
        self.user.is_staff = True
        self.user.save()
        self.assertFalse(self.theme.show_staff_pages)
        self.assertIsInstance(H(self._req(self.user, 'home')), dict)

    def test_no_resolver_match_is_client_page(self):
        # 404 и прочие запросы без маршрута: resolver_match = None (или атрибута нет вовсе)
        self.assertFalse(self.theme.show_staff_pages)
        request = self._req(self.user)
        self.assertIsNone(request.resolver_match)
        self.assertIsInstance(H(request), dict)
        del request.resolver_match
        self.assertFalse(hasattr(request, 'resolver_match'))
        self.assertIsInstance(H(request), dict)
        self._update(show_clients=False)
        self.assertIsNone(H(request))

    def test_database_error_returns_none_and_logs_once(self):
        with mock.patch.object(HolidayTheme, 'active', side_effect=DatabaseError):
            with self.assertLogs('mainview.context_processors', 'WARNING') as logs:
                f = holiday_theme(self._req())['HOLIDAY']
                self.assertIsNone(f())
                self.assertIsNone(f())
        self.assertEqual(len(logs.records), 1)

    def test_lazy_no_queries_until_accessed(self):
        request = self._req()
        with CaptureQueriesContext(connection) as q:
            ctx = holiday_theme(request)
        self.assertEqual(len(q), 0)
        with CaptureQueriesContext(connection) as q:
            first = ctx['HOLIDAY']()
            second = ctx['HOLIDAY']()
        self.assertEqual(len([x for x in q if 'mainview_holidaytheme' in x['sql']]), 1)
        self.assertIs(first, second)

    def test_decor_payload(self):
        d = H(self._req())
        self.assertEqual(set(d), {'decor', 'banner'})
        self.assertEqual(set(d['decor']), DECOR_KEYS)
        self.assertEqual(d['decor'], {
            'effect': 'snow', 'density': 'mid', 'garland': True, 'drift': True, 'wreaths': True,
            'logo': 'hat', 'effectImage': None, 'logoImage': None, 'mediaUrl': '/media/',
        })
        self.assertIsNone(d['banner'])

    def test_custom_image_urls_absolute(self):
        use_temp_media(self)
        self.theme.effect = 'custom'
        self.theme.effect_image = _png('e.png')
        self.theme.logo_decor = 'custom'
        self.theme.logo_image = _png('l.png')
        self.theme.save()
        decor = H(self._req())['decor']
        self.assertEqual(decor['effect'], 'custom')
        self.assertEqual(decor['logo'], 'custom')
        for key in ('effectImage', 'logoImage'):
            self.assertTrue(decor[key].startswith('/'), decor[key])
            self.assertTrue(decor[key].startswith(decor['mediaUrl']), decor[key])
            self.assertIn('holiday/', decor[key])

    def test_banner_kk_falls_back_to_ru(self):
        self._update(banner_enabled=True, banner_text_kk='')
        with translation.override('kk'):
            banner = H(self._req())['banner']
        self.assertEqual(banner['text'], self.theme.banner_text_ru)
        self.assertEqual(banner['link_text'], 'Байланыстар')

    def test_banner_link_text_fallback(self):
        self._update(banner_enabled=True, banner_link_text_ru='', banner_link_text_kk='',
                     banner_link_text_en='')
        with translation.override('ru'):
            banner = H(self._req())['banner']
        self.assertEqual(banner['link_text'], 'Подробнее')

    def test_banner_payload(self):
        self._update(banner_enabled=True)
        with translation.override('en'):
            banner = H(self._req())['banner']
        self.assertEqual(banner, {
            'text': NEW_YEAR_DEFAULTS['banner_text_en'], 'link': '/info/contacts/',
            'link_text': 'Contacts', 'bg': '#c53030', 'fg': '#ffffff',
            'key': self.theme.banner_close_key,
        })

    def test_unknown_language_is_ru(self):
        self._update(banner_enabled=True)
        with translation.override('de'):
            banner = H(self._req())['banner']
        self.assertEqual(banner['text'], NEW_YEAR_DEFAULTS['banner_text_ru'])

    def test_banner_colors(self):
        self._update(banner_enabled=True, banner_color='green')
        banner = H(self._req())['banner']
        self.assertEqual((banner['bg'], banner['fg']), ('#276749', '#ffffff'))
        self._update(banner_color='purple')  # в обход choices → красный
        banner = H(self._req())['banner']
        self.assertEqual((banner['bg'], banner['fg']), ('#c53030', '#ffffff'))

    def test_close_cookie_hides_banner_keeps_decor(self):
        self._update(banner_enabled=True)
        d = H(self._req(cookie=self.theme.banner_close_key))
        self.assertIsNone(d['banner'])
        self.assertEqual(set(d['decor']), DECOR_KEYS)

    def test_close_key_changes_after_save(self):
        self._update(banner_enabled=True)
        key1 = self.theme.banner_close_key
        with mock.patch('django.utils.timezone.now',
                        return_value=self.theme.updated_at + timedelta(seconds=5)):
            self.theme.save()
        banner = H(self._req(cookie=key1))['banner']
        self.assertIsNotNone(banner)
        self.assertNotEqual(banner['key'], key1)

    def test_stale_or_garbage_cookie_shows_banner(self):
        self._update(banner_enabled=True)
        for cookie in ('garbage', '', f'{self.theme.pk}-0'):
            with self.subTest(cookie=cookie):
                self.assertIsNotNone(H(self._req(cookie=cookie))['banner'])

    def test_inconsistent_theme_renders_safely(self):
        self._update(effect='custom', logo_decor='custom', banner_enabled=True,
                     banner_text_ru='', banner_link='//evil.example')
        d = H(self._req())
        self.assertIsNone(d['decor']['effectImage'])
        self.assertIsNone(d['decor']['logoImage'])
        self.assertIsNone(d['banner'])
        self._update(banner_text_ru='x')
        self.assertEqual(H(self._req())['banner']['link'], '')


class StaffPagesTests(SimpleTestCase):
    NAV = ['shipped_cn', 'goods_arrival', 'arrival_summary', 'arrival_history', 'reschedule_arrival', 'unidentified',
           'update_tracks', 'print_documents', 'delivery', 'pp_acceptance', 'extradition', 'warehouse',
           'pp_extradition_history', 'attention_required', 'dibuyer_payments', 'confirm', 'pickup_change_requests',
           'blocks_management', 'support_inbox', 'finance_summary', 'analytics_dashboard', 'news_manage',
           'notification_logs', 'notification_mutes', 'service', 'role_management']
    CHILD = {'goods_arrival_session': {'session_id': 1}, 'goods_arrival_history': {'session_id': 1},
             'warehouse_inventory': {}, 'warehouse_reassign': {'pickup_id': 1},
             'inventory_session_view': {'session_id': 1},
             'pp_acceptance_detail': {'pickup_id': 1, 'date_str': '2026-12-08'},
             'service_client_transfer': {}, 'role_edit': {'user_id': 1}, 'bulk_job_page': {'job_id': 1},
             'news_post_create': {}, 'news_post_edit': {'pk': 1}, 'arrival_history_months': {'year': 2026},
             'arrival_history_days': {'year': 2026, 'month': 12},
             'arrival_history_day_detail': {'year': 2026, 'month': 12, 'day': 8}}

    def test_nav_names_in_set(self):
        nav_names = [item[1] for _title, _colors, items in NAV_GROUPS for item in items]
        for name in self.NAV + [n for n in nav_names if n != 'admin:index']:
            with self.subTest(name=name):
                self.assertIn(name, STAFF_PAGE_URL_NAMES)
        self.assertNotIn('admin:index', STAFF_PAGE_URL_NAMES)
        self.assertEqual(len(STAFF_PAGE_URL_NAMES), len(self.NAV) + len(self.CHILD))
        self.assertIsInstance(STAFF_PAGE_URL_NAMES, frozenset)

    def test_child_names_in_set_and_resolve(self):
        self.assertEqual(len(self.CHILD), 14)
        for name, kwargs in self.CHILD.items():
            with self.subTest(name=name):
                self.assertIn(name, STAFF_PAGE_URL_NAMES)
                self.assertEqual(resolve(reverse(name, kwargs=kwargs)).url_name, name)


class HolidayRenderTests(TestCase):
    """Гость, настоящий рендер страниц (self.client)."""

    def setUp(self):
        HolidayTheme.objects.all().delete()
        self.theme = HolidayTheme.objects.create(**NEW_YEAR_DEFAULTS, is_active=True)

    def _update(self, **kwargs):
        HolidayTheme.objects.filter(pk=self.theme.pk).update(**kwargs)
        self.theme.refresh_from_db()

    def _home(self):
        with translation.override('ru'):
            response = self.client.get('/', HTTP_ACCEPT_LANGUAGE='ru')
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_home_has_decor_json_and_script(self):
        html = self._home()
        self.assertIn('id="holiday-theme"', html)
        self.assertIn('scripts/holiday.js?v=', html)
        m = re.search(r'<script id="holiday-theme" type="application/json">(.*?)</script>', html, re.S)
        self.assertIsNotNone(m)
        data = json.loads(m.group(1))
        self.assertEqual(set(data), DECOR_KEYS)
        self.assertNotIn('banner', data)

    def test_login_page_has_theme(self):
        response = self.client.get(reverse('login'))
        self.assertContains(response, 'id="holiday-theme"')

    def test_no_markup_when_inactive(self):
        self._update(is_active=False, banner_enabled=True)
        html = self._home()
        for needle in ('holiday-theme', 'holiday-banner', 'holiday.js'):
            self.assertNotIn(needle, html)

    def test_banner_absent_when_disabled(self):
        html = self._home()
        self.assertNotIn('id="holiday-banner"', html)
        self.assertNotIn('hd-banner', html)

    def test_banner_before_header(self):
        self._update(banner_enabled=True)
        html = self._home()
        self.assertLess(html.index('id="holiday-banner"'), html.index('ic-header'))
        self.assertIn(NEW_YEAR_DEFAULTS['banner_text_ru'], html)
        self.assertIn('background-color:#c53030;color:#ffffff', html)

    def test_banner_text_escaped(self):
        self._update(banner_enabled=True, banner_text_ru='<script>alert(1)</script>')
        html = self._home()
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', html)
        self.assertNotIn('<script>alert(1)', html)

    def test_banner_garland_padding(self):
        self._update(banner_enabled=True, garland=True)
        html = self._home()
        self.assertIn('class="hd-banner hd-banner--garland"', html)
        self.assertIn('.hd-banner--garland{padding-top:24px}', html)
        self._update(garland=False)
        html = self._home()
        self.assertIn('class="hd-banner"', html)
        self.assertNotIn('hd-banner--garland', html)
        self.assertNotIn('padding-top:24px', html)

    def test_banner_link_only_when_set(self):
        self._update(banner_enabled=True, banner_link='')
        html = self._home()
        seg = html[html.index('id="holiday-banner"'):html.index('ic-header')]
        self.assertNotIn('<a ', seg)
        self._update(banner_link='/info/contacts/')
        html = self._home()
        seg = html[html.index('id="holiday-banner"'):html.index('ic-header')]
        self.assertIn('href="/info/contacts/"', seg)
        self.assertIn('Контакты', seg)

    def test_banner_close_markup(self):
        self._update(banner_enabled=True)
        html = self._home()
        self.assertIn(f'data-holiday-banner-key="{self.theme.banner_close_key}"', html)
        self.assertIn('data-holiday-banner-close', html)
        self.assertIn('aria-label="Закрыть"', html)

    def test_closed_cookie_hides_banner_until_save(self):
        self._update(banner_enabled=True)
        self.client.cookies[CLOSE_COOKIE] = self.theme.banner_close_key
        html = self._home()
        self.assertNotIn('id="holiday-banner"', html)
        self.assertIn('id="holiday-theme"', html)
        with mock.patch('django.utils.timezone.now',
                        return_value=self.theme.updated_at + timedelta(seconds=5)):
            self.theme.save()
        self.assertIn('id="holiday-banner"', self._home())

    def test_markers_on_home(self):
        html = self._home()
        self.assertEqual(html.count('data-holiday-topbar'), 2)
        self.assertGreaterEqual(html.count('data-holiday-logo'), 3)

    def test_inconsistent_theme_home_renders(self):
        self._update(effect='custom', logo_decor='custom', banner_enabled=True,
                     banner_text_ru='x', banner_link='//evil.example')
        html = self._home()
        self.assertNotIn('href="//evil', html)
        self.assertIn('id="holiday-banner"', html)
        self._update(banner_text_ru='')
        html = self._home()
        self.assertNotIn('id="holiday-banner"', html)

    def test_404_with_active_theme_is_not_500(self):
        with self.assertLogs('django.request', 'WARNING'):  # «Not Found» — ожидаемо, не в вывод
            response = self.client.get('/no-such-page-holiday/')
        self.assertEqual(response.status_code, 404)


class HolidayScriptContractTests(SimpleTestCase):
    """Скрипт украшений (Task 4): читает JSON из шаблона, плашку не строит, свои картинки — только с mediaUrl."""

    def test_script_contract(self):
        js = (settings.BASE_DIR / 'mainview/static/scripts/holiday.js').read_text(encoding='utf-8')
        for s in ["getElementById('holiday-theme')", 'data-holiday-topbar', 'data-holiday-logo',
                  'data-holiday-banner-close', 'holiday_banner_closed=', 'SameSite=Lax',
                  'orientationchange', 'prefers-reduced-motion', 'mediaUrl']:
            self.assertIn(s, js)
        for s in ['window.__HOLIDAY', 'sessionStorage', 'confetti', 'petals', 'images/logo.png', '.hd-banner']:
            self.assertNotIn(s, js)


class HolidayTranslationTests(SimpleTestCase):
    MSGS = [
        'Сейчас включена тема «%(name)s». Сначала отключите её.',
        'Одновременно может быть включена только одна праздничная тема.',
        'Подробнее', 'Праздничные темы', 'Украшения', 'Гирлянда', 'Сугроб', 'Венки',
        'Для эффекта «Своя картинка» загрузите картинку.', 'Только PNG или WebP.',
        'Праздничная тема', 'Название', 'Включена', 'Что падает', 'Своя картинка эффекта',
        'Сколько падает', 'Сугроб на шапке', 'Украшение логотипа', 'Своя картинка на логотип',
        'Плашка вкл/выкл', 'Текст плашки (рус.)', 'Текст плашки (каз.)', 'Текст плашки (англ.)',
        'Ссылка плашки', 'Подпись ссылки (рус.)', 'Подпись ссылки (каз.)',
        'Подпись ссылки (англ.)', 'Цвет плашки', 'Показывать гостям', 'Показывать клиентам',
        'Показывать на рабочих экранах сотрудников', 'Изменена',
        'Снег', 'Своя картинка', 'Мало', 'Средне', 'Много', 'Шапка Деда Мороза',
        'Красный', 'Зелёный', 'Синий', 'Тёмный',
        'Для украшения логотипа «Своя картинка» загрузите картинку.',
        'Чтобы показать плашку, заполните текст плашки на русском.',
        'Ссылка должна начинаться с «/» (страница сайта) или «https://».',
        'Файл картинки не найден. Загрузите его заново или очистите поле.',
        'Файл больше 300 КБ.', 'Картинка больше 512×512 пикселей.',
        'Тема', 'Плашка', 'Где показывать', 'Картинка эффекта', 'Картинка на логотип',
    ]

    def test_new_strings_translated(self):
        from django.utils.translation import gettext as _
        for lang in ('kk', 'en'):
            with translation.override(lang):
                for m in self.MSGS:
                    t = _(m)
                    self.assertNotEqual(t, m, (lang, m))
                    if '%(name)s' in m:
                        self.assertIn('%(name)s', t)
        with translation.override('ru'):
            for m in self.MSGS:
                self.assertEqual(_(m), m)

    def test_none_choice_with_context(self):
        from django.utils.translation import pgettext
        for lang, expected in (('kk', 'Жоқ'), ('en', 'None'), ('ru', 'Нет')):
            with translation.override(lang):
                self.assertEqual(pgettext('holiday', 'Нет'), expected)
