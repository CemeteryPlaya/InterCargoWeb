from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from django.core.validators import FileExtensionValidator
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy as _, pgettext_lazy

from mainview.holiday import (
    ACTIVE_CONFLICT_MESSAGE,
    SINGLE_ACTIVE_MESSAGE,
    validate_banner_link,
    validate_holiday_image,
)

EFFECT_CHOICES = [
    ('none', pgettext_lazy('holiday', 'Нет')),
    ('snow', _('Снег')),
    ('custom', _('Своя картинка')),
]
DENSITY_CHOICES = [
    ('low', _('Мало')),
    ('mid', _('Средне')),
    ('high', _('Много')),
]
LOGO_CHOICES = [
    ('none', pgettext_lazy('holiday', 'Нет')),
    ('hat', _('Шапка Деда Мороза')),
    ('custom', _('Своя картинка')),
]
COLOR_CHOICES = [
    ('red', _('Красный')),
    ('green', _('Зелёный')),
    ('blue', _('Синий')),
    ('dark', _('Тёмный')),
]

_LANGS = ('ru', 'kk', 'en')


def _holiday_image_field(verbose_name):
    return models.ImageField(
        verbose_name, upload_to='holiday/', blank=True,
        validators=[FileExtensionValidator(['png', 'webp']), validate_holiday_image],
    )


class HolidayTheme(models.Model):
    """Праздничная тема сайта (украшения, эффект, плашка). Включена может быть только одна."""

    name = models.CharField(_('Название'), max_length=60, unique=True)
    is_active = models.BooleanField(_('Включена'), default=False)

    effect = models.CharField(_('Что падает'), max_length=10, choices=EFFECT_CHOICES, default='none')
    effect_image = _holiday_image_field(_('Своя картинка эффекта'))
    density = models.CharField(_('Сколько падает'), max_length=10, choices=DENSITY_CHOICES, default='mid')
    garland = models.BooleanField(_('Гирлянда'), default=False)
    drift = models.BooleanField(_('Сугроб на шапке'), default=False)
    wreaths = models.BooleanField(_('Венки'), default=False)
    logo_decor = models.CharField(_('Украшение логотипа'), max_length=10, choices=LOGO_CHOICES,
                                  default='none')
    logo_image = _holiday_image_field(_('Своя картинка на логотип'))

    banner_enabled = models.BooleanField(_('Плашка вкл/выкл'), default=False)
    banner_text_ru = models.CharField(_('Текст плашки (рус.)'), max_length=200, blank=True)
    banner_text_kk = models.CharField(_('Текст плашки (каз.)'), max_length=200, blank=True)
    banner_text_en = models.CharField(_('Текст плашки (англ.)'), max_length=200, blank=True)
    banner_link = models.CharField(_('Ссылка плашки'), max_length=200, blank=True,
                                   validators=[validate_banner_link])
    banner_link_text_ru = models.CharField(_('Подпись ссылки (рус.)'), max_length=40, blank=True)
    banner_link_text_kk = models.CharField(_('Подпись ссылки (каз.)'), max_length=40, blank=True)
    banner_link_text_en = models.CharField(_('Подпись ссылки (англ.)'), max_length=40, blank=True)
    banner_color = models.CharField(_('Цвет плашки'), max_length=10, choices=COLOR_CHOICES,
                                    default='red')

    show_guests = models.BooleanField(_('Показывать гостям'), default=True)
    show_clients = models.BooleanField(_('Показывать клиентам'), default=True)
    show_staff_pages = models.BooleanField(_('Показывать на рабочих экранах сотрудников'),
                                           default=False)

    updated_at = models.DateTimeField(_('Изменена'), auto_now=True)

    class Meta:
        ordering = ['name']
        verbose_name = _('Праздничная тема')
        verbose_name_plural = _('Праздничные темы')
        constraints = [
            models.UniqueConstraint(
                fields=['is_active'],
                condition=Q(is_active=True),
                name='single_active_holiday_theme',
                violation_error_message=SINGLE_ACTIVE_MESSAGE,
            ),
        ]

    def __str__(self):
        return self.name

    @classmethod
    def active(cls):
        """Включённая тема или None (один запрос)."""
        return cls.objects.filter(is_active=True).first()

    def clean(self):
        # Только ошибка is_active привязана к полю; остальные — non-field: в строке списка
        # админки есть не все поля, и ошибка на отсутствующее поле дала бы 500.
        errors = {}
        if self.is_active:
            other = HolidayTheme.objects.filter(is_active=True).exclude(pk=self.pk).first()
            if other is not None:
                errors['is_active'] = [ACTIVE_CONFLICT_MESSAGE % {'name': other.name}]
        non_field = []
        if self.effect == 'custom' and not self.effect_image:
            non_field.append(_('Для эффекта «Своя картинка» загрузите картинку.'))
        if self.logo_decor == 'custom' and not self.logo_image:
            non_field.append(_('Для украшения логотипа «Своя картинка» загрузите картинку.'))
        if self.banner_enabled and not self.banner_text_ru.strip():
            non_field.append(_('Чтобы показать плашку, заполните текст плашки на русском.'))
        if non_field:
            errors[NON_FIELD_ERRORS] = non_field
        if errors:
            raise ValidationError(errors)

    @staticmethod
    def _lang_code(lang):
        code = (lang or '').split('-')[0].lower()
        return code if code in _LANGS else 'ru'

    def banner_text_for(self, lang: str) -> str:
        """Текст плашки на языке страницы; пусто → ru."""
        return getattr(self, f'banner_text_{self._lang_code(lang)}') or self.banner_text_ru

    def banner_link_text_for(self, lang: str) -> str:
        """Подпись ссылки на языке страницы; пусто → ru; и ru пусто → «Подробнее»."""
        return (getattr(self, f'banner_link_text_{self._lang_code(lang)}')
                or self.banner_link_text_ru
                or str(_('Подробнее')))

    @property
    def banner_close_key(self) -> str:
        """Значение cookie закрытия: меняется при каждом сохранении темы; '' у несохранённой."""
        if self.pk is None or self.updated_at is None:
            return ''
        return f'{self.pk}-{int(self.updated_at.timestamp())}'
