import hashlib
import secrets

from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _


def _hash(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


class McpToken(models.Model):
    name = models.CharField(max_length=100, verbose_name=_("Название"))
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='mcp_tokens',
        verbose_name=_("Пользователь"))
    token_hash = models.CharField(max_length=64, unique=True, verbose_name=_("Хеш ключа"))
    prefix = models.CharField(max_length=8, verbose_name=_("Начало ключа"))
    allow_actions = models.BooleanField(default=False, verbose_name=_("Разрешить действия"))
    created_at = models.DateTimeField(auto_now_add=True, verbose_name=_("Создан"))
    last_used_at = models.DateTimeField(null=True, blank=True, verbose_name=_("Последнее использование"))
    revoked_at = models.DateTimeField(null=True, blank=True, verbose_name=_("Отозван"))

    class Meta:
        verbose_name = _("Ключ MCP")
        verbose_name_plural = _("Ключи MCP")
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.name} ({self.prefix}…)"

    @property
    def is_revoked(self):
        return self.revoked_at is not None

    @classmethod
    def issue(cls, user, name, allow_actions=False, instance=None):
        """Создаёт ключ; возвращает (токен, сырой ключ). Сырой ключ нигде не хранится."""
        raw = secrets.token_urlsafe(32)
        token = instance if instance is not None else cls()
        token.user = user
        token.name = name
        token.allow_actions = allow_actions
        token.token_hash = _hash(raw)
        token.prefix = raw[:8]
        token.save()
        return token, raw

    @classmethod
    def authenticate(cls, raw):
        if not raw:
            return None
        return cls.objects.filter(token_hash=_hash(raw), revoked_at__isnull=True, user__is_active=True).select_related('user').first()


class McpCallLog(models.Model):
    token = models.ForeignKey(
        McpToken, on_delete=models.SET_NULL, null=True, blank=True, related_name='calls',
        verbose_name=_("Ключ"))
    tool = models.CharField(max_length=100, verbose_name=_("Инструмент"))
    arguments = models.JSONField(default=dict, blank=True, verbose_name=_("Аргументы"))
    ok = models.BooleanField(default=True, verbose_name=_("Успешно"))
    error = models.TextField(blank=True, default='', verbose_name=_("Ошибка"))
    duration_ms = models.PositiveIntegerField(default=0, verbose_name=_("Длительность, мс"))
    created_at = models.DateTimeField(default=timezone.now, db_index=True, verbose_name=_("Время"))

    class Meta:
        verbose_name = _("Вызов MCP")
        verbose_name_plural = _("Журнал вызовов MCP")
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.tool} @ {self.created_at:%Y-%m-%d %H:%M:%S}"


class ErrorEvent(models.Model):
    PROCESS_WEB = 'web'
    PROCESS_QCLUSTER = 'qcluster'
    PROCESS_BOT = 'bot'
    PROCESS_OTHER = 'other'
    PROCESS_CHOICES = [
        (PROCESS_WEB, _("Сайт")),
        (PROCESS_QCLUSTER, _("Фоновые задачи")),
        (PROCESS_BOT, _("Бот")),
        (PROCESS_OTHER, _("Другое")),
    ]

    fingerprint = models.CharField(max_length=40, unique=True, verbose_name=_("Отпечаток"))
    logger = models.CharField(max_length=200, verbose_name=_("Логгер"))
    level = models.CharField(max_length=20, verbose_name=_("Уровень"))
    exc_type = models.CharField(max_length=200, blank=True, default='', verbose_name=_("Тип исключения"))
    message = models.TextField(blank=True, default='', verbose_name=_("Сообщение"))
    location = models.CharField(max_length=300, blank=True, default='', verbose_name=_("Место"))
    path = models.CharField(max_length=500, blank=True, default='', verbose_name=_("URL запроса"))
    traceback = models.TextField(blank=True, default='', verbose_name=_("Трейсбек"))
    process = models.CharField(
        max_length=10, choices=PROCESS_CHOICES, default=PROCESS_OTHER, verbose_name=_("Процесс"))
    count = models.PositiveIntegerField(default=1, verbose_name=_("Повторов"))
    count_at_last_alert = models.PositiveIntegerField(default=0, verbose_name=_("Повторов при последней тревоге"))
    first_seen = models.DateTimeField(default=timezone.now, verbose_name=_("Впервые"))
    last_seen = models.DateTimeField(default=timezone.now, verbose_name=_("Последний раз"))
    resolved_at = models.DateTimeField(null=True, blank=True, verbose_name=_("Решена"))
    last_alert_at = models.DateTimeField(null=True, blank=True, verbose_name=_("Последняя тревога"))

    class Meta:
        verbose_name = _("Ошибка")
        verbose_name_plural = _("Ошибки")
        ordering = ['-last_seen']

    def __str__(self):
        return f"{self.exc_type or self.logger}: {self.message[:60]}"
