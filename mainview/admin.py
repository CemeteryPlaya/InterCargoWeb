from django.contrib import admin
from django.core.exceptions import ValidationError
from django.forms import BaseModelFormSet
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _

from mainview.holiday import ACTIVE_CONFLICT_MESSAGE, SINGLE_ACTIVE_MESSAGE
from mainview.models import HolidayTheme


class HolidayThemeChangelistFormSet(BaseModelFormSet):
    """Набор форм списка: итоговое число включённых тем не больше одной.

    Проверка идёт по итогу всего набора, поэтому «выключить A и включить B» одним
    сохранением тоже отклоняется (в базе A ещё включена на момент проверки).
    """

    def clean(self):
        super().clean()
        row_pks = [f.instance.pk for f in self.forms if f.instance.pk is not None]
        in_db = HolidayTheme.objects.filter(is_active=True).exclude(pk__in=row_pks).count()
        checked = sum(
            1 for f in self.forms
            if not self._should_delete_form(f) and f.cleaned_data.get('is_active')
        )
        if in_db + checked > 1:
            current = HolidayTheme.active()
            if current is not None:
                raise ValidationError(ACTIVE_CONFLICT_MESSAGE % {'name': current.name})
            raise ValidationError(SINGLE_ACTIVE_MESSAGE)


@admin.register(HolidayTheme)
class HolidayThemeAdmin(admin.ModelAdmin):
    list_display = ('name', 'is_active', 'effect', 'decorations', 'banner_enabled', 'updated_at')
    list_editable = ('is_active',)
    list_display_links = ('name',)
    readonly_fields = ('effect_image_preview', 'logo_image_preview')
    fieldsets = (
        (_('Тема'), {'fields': ('name', 'is_active')}),
        (_('Украшения'), {'fields': (
            'effect', 'effect_image', 'effect_image_preview', 'density', 'garland', 'drift',
            'wreaths', 'logo_decor', 'logo_image', 'logo_image_preview',
        )}),
        (_('Плашка'), {'fields': (
            'banner_enabled', 'banner_text_ru', 'banner_text_kk', 'banner_text_en',
            'banner_link', 'banner_link_text_ru', 'banner_link_text_kk', 'banner_link_text_en',
            'banner_color',
        )}),
        (_('Где показывать'), {'fields': ('show_guests', 'show_clients', 'show_staff_pages')}),
    )

    def get_changelist_formset(self, request, **kwargs):
        return super().get_changelist_formset(
            request, formset=HolidayThemeChangelistFormSet, **kwargs)

    @staticmethod
    def _preview(f):
        if not f:
            return '—'
        return format_html('<img src="{}" alt="" style="max-height:64px">', f.url)

    @admin.display(description=_('Картинка эффекта'))
    def effect_image_preview(self, obj):
        return self._preview(obj.effect_image) if obj else '—'

    @admin.display(description=_('Картинка на логотип'))
    def logo_image_preview(self, obj):
        return self._preview(obj.logo_image) if obj else '—'

    @admin.display(description=_('Украшения'))
    def decorations(self, obj):
        parts = []
        if obj.garland:
            parts.append(_('Гирлянда'))
        if obj.drift:
            parts.append(_('Сугроб'))
        if obj.wreaths:
            parts.append(_('Венки'))
        if obj.logo_decor != 'none':
            parts.append(obj.get_logo_decor_display())
        return ', '.join(str(p) for p in parts) or '—'

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser
