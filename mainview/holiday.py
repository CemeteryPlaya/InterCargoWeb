"""Праздничные темы: константы, проверки полей и данные начальной темы.

Модели здесь не импортируются (модуль нужен и `models.py`, и `apps.py`).
"""
import re

from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _
from PIL import Image

# Ссылка плашки: путь сайта «/…» (но не «//» и не «/\» — браузер счёл бы их чужим сайтом)
# или «https://…»; пробелы и управляющие символы запрещены. Только fullmatch: «$» пропустил
# бы перевод строки в конце. Та же константа повторно проверяет ссылку перед выводом.
BANNER_LINK_RE = re.compile(r'(?:/(?![/\\])|https://)[^\s\x00-\x1f\x7f]*')


def is_safe_banner_link(value: str) -> bool:
    return bool(value) and BANNER_LINK_RE.fullmatch(value) is not None


def validate_banner_link(value: str) -> None:
    if not value:
        return
    if not is_safe_banner_link(value):
        raise ValidationError(_('Ссылка должна начинаться с «/» (страница сайта) или «https://».'))


MAX_IMAGE_BYTES = 300 * 1024
MAX_IMAGE_SIDE = 512
ALLOWED_IMAGE_FORMATS = {'PNG', 'WEBP'}
MISSING_IMAGE_MESSAGE = _('Файл картинки не найден. Загрузите его заново или очистите поле.')


def validate_holiday_image(value) -> None:
    """Проверка картинки темы: размер файла, реальный формат (Pillow) и размер в пикселях.

    Принимает `UploadedFile` (новая загрузка) или `FieldFile` (уже сохранённая картинка).
    Расширение файла проверяет `FileExtensionValidator`; здесь — содержимое.
    """
    if not value:
        return
    # Сохранённая картинка могла пропасть из MEDIA_ROOT: размер читается с диска.
    try:
        size = value.size
    except FileNotFoundError:
        raise ValidationError(MISSING_IMAGE_MESSAGE) from None
    if size > MAX_IMAGE_BYTES:
        raise ValidationError(_('Файл больше 300 КБ.'))
    # Сохранённый FieldFile открывается при чтении — закрываем его за собой;
    # у новой загрузки файл уже открыт, его только перематываем.
    was_closed = getattr(value, 'closed', False)
    try:
        value.seek(0)
        with Image.open(value) as img:
            fmt = img.format
            width, height = img.size
    except FileNotFoundError:
        raise ValidationError(MISSING_IMAGE_MESSAGE) from None
    except Exception:
        raise ValidationError(_('Только PNG или WebP.')) from None
    finally:
        try:
            if was_closed:
                value.close()
            else:
                value.seek(0)
        except Exception:
            pass
    if fmt not in ALLOWED_IMAGE_FORMATS:
        raise ValidationError(_('Только PNG или WebP.'))
    if width > MAX_IMAGE_SIDE or height > MAX_IMAGE_SIDE:
        raise ValidationError(_('Картинка больше 512×512 пикселей.'))


# Цвета плашки: ключ → (фон, текст). Ссылка — цветом текста, подчёркнутая.
BANNER_COLORS: dict[str, tuple[str, str]] = {
    'red': ('#c53030', '#ffffff'),
    'green': ('#276749', '#ffffff'),
    'blue': ('#2b6cb0', '#ffffff'),
    'dark': ('#1a202c', '#ffffff'),
}

ACTIVE_CONFLICT_MESSAGE = _('Сейчас включена тема «%(name)s». Сначала отключите её.')
SINGLE_ACTIVE_MESSAGE = _('Одновременно может быть включена только одна праздничная тема.')

# Cookie закрытия плашки: значение — HolidayTheme.banner_close_key.
CLOSE_COOKIE = 'holiday_banner_closed'

# Начальная тема (создаётся выключенной, только в пустую таблицу). Это данные, не _().
NEW_YEAR_DEFAULTS: dict = {
    'name': 'Новый год',
    'effect': 'snow',
    'density': 'mid',
    'garland': True,
    'drift': True,
    'wreaths': True,
    'logo_decor': 'hat',
    'banner_enabled': False,
    'banner_text_ru': '31 декабря работаем до 15:00, 1–2 января — выходные. С наступающим!',
    'banner_text_kk': ('31 желтоқсанда 15:00-ге дейін жұмыс істейміз, 1–2 қаңтар — демалыс күндері. '
                       'Жаңа жылыңызбен!'),
    'banner_text_en': 'On December 31 we work until 15:00; January 1–2 are days off. Happy New Year!',
    'banner_link': '/info/contacts/',
    'banner_link_text_ru': 'Контакты',
    'banner_link_text_kk': 'Байланыстар',
    'banner_link_text_en': 'Contacts',
    'banner_color': 'red',
}
