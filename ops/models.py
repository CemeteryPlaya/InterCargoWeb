import datetime
import hashlib
import secrets

from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from ops.autofix_limits import PAUSE_WINDOW_SLACK_MIN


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
    allowed_tools = models.JSONField(
        null=True, blank=True, verbose_name=_("Разрешённые инструменты"),
        help_text=_("Пусто (null) — все инструменты; иначе только перечисленные."))

    class Meta:
        verbose_name = _("Ключ MCP")
        verbose_name_plural = _("Ключи MCP")
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.name} ({self.prefix}…)"

    @property
    def is_revoked(self):
        return self.revoked_at is not None

    def tool_allowed(self, name):
        """null = все инструменты; иначе имя должно быть в списке."""
        return self.allowed_tools is None or name in self.allowed_tools

    @classmethod
    def issue(cls, user, name, allow_actions=False, instance=None, allowed_tools=None):
        """Создаёт ключ; возвращает (токен, сырой ключ). Сырой ключ нигде не хранится."""
        raw = secrets.token_urlsafe(32)
        token = instance if instance is not None else cls()
        token.user = user
        token.name = name
        token.allow_actions = allow_actions
        if allowed_tools is not None:
            token.allowed_tools = list(allowed_tools)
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
    ignored_at = models.DateTimeField(null=True, blank=True, verbose_name=_("Игнор с"))
    ignored_until = models.DateTimeField(null=True, blank=True, verbose_name=_("Игнор до"))
    ignore_reason = models.CharField(
        max_length=200, blank=True, default='', db_default='', verbose_name=_("Причина игнора"))
    ignore_baseline = models.FloatField(null=True, blank=True, verbose_name=_("Базовая частота игнора"))
    ignore_window_start = models.DateTimeField(null=True, blank=True, verbose_name=_("Начало окна игнора"))
    ignore_window_count = models.PositiveIntegerField(
        default=0, db_default=0, verbose_name=_("Повторов в окне игнора"))

    class Meta:
        verbose_name = _("Ошибка")
        verbose_name_plural = _("Ошибки")
        ordering = ['-last_seen']

    def __str__(self):
        return f"{self.exc_type or self.logger}: {self.message[:60]}"

    @property
    def is_ignored(self):
        if self.ignored_at is None:
            return False
        return self.ignored_until is None or self.ignored_until > timezone.now()


class FixRequest(models.Model):
    class Status(models.TextChoices):
        PENDING = 'pending', _("Ожидает")
        GO = 'go', _("В работе")
        STOPPED = 'stopped', _("Остановлена владельцем")
        MERGED = 'merged', _("Слита")
        PR_ONLY = 'pr_only', _("Только PR")
        CLOSED = 'closed', _("Закрыта")
        FAILED = 'failed', _("Сбой")
        SKIPPED = 'skipped', _("Пропущена")
        ABANDONED = 'abandoned', _("Брошена")

    errors = models.ManyToManyField(ErrorEvent, related_name='fix_requests', verbose_name=_("Ошибки"))
    summary = models.TextField(max_length=1000, verbose_name=_("Суть"))
    plan = models.TextField(max_length=3000, verbose_name=_("План"))
    version = models.CharField(max_length=20, verbose_name=_("Версия"))
    risky_notifications = models.BooleanField(default=False, verbose_name=_("Затрагивает уведомления"))
    informational = models.BooleanField(
        default=False, db_default=False, verbose_name=_("Информационный план"))
    pr_url = models.CharField(max_length=200, blank=True, default='', verbose_name=_("PR"))
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.PENDING, verbose_name=_("Статус"))
    failure_kind = models.CharField(max_length=20, blank=True, default='', verbose_name=_("Вид сбоя"))
    created_at = models.DateTimeField(default=timezone.now, verbose_name=_("Создана"))
    deadline_at = models.DateTimeField(null=True, blank=True, verbose_name=_("Срок окна «Стоп»"))
    stopped_at = models.DateTimeField(null=True, blank=True, verbose_name=_("Остановлена"))
    stopped_by = models.CharField(max_length=64, blank=True, default='', verbose_name=_("Кем остановлена"))
    result_note = models.TextField(blank=True, default='', verbose_name=_("Итог"))
    messages = models.JSONField(default=list, blank=True, verbose_name=_("Сообщения владельцу"))
    token = models.ForeignKey(
        McpToken, on_delete=models.SET_NULL, null=True, blank=True, related_name='fix_requests',
        verbose_name=_("Ключ"))

    class Meta:
        verbose_name = _("Запрос на исправление")
        verbose_name_plural = _("Запросы на исправление")
        ordering = ['-created_at']
        constraints = [
            # Не больше одного активного запроса; гонку двух создателей закрывает БД.
            models.UniqueConstraint(
                models.Value(1), name='ops_single_active_fix',
                condition=models.Q(status__in=['pending', 'go'])),
        ]

    def __str__(self):
        return f"#{self.pk} {self.status}"


class NotificationPause(models.Model):
    class Outcome(models.TextChoices):
        NONE = '', _("Не завершена")
        AUTO_SENT = 'auto_sent', _("Отправлено автоматически")
        HELD = 'held', _("Удержано")
        OWNER_SENT = 'owner_sent', _("Отправлено владельцем")
        OWNER_DROPPED = 'owner_dropped', _("Удалено владельцем")
        EXPIRED_DROPPED = 'expired_dropped', _("Удалено по сроку")

    reason = models.CharField(max_length=200, verbose_name=_("Причина"))
    sha = models.CharField(max_length=40, blank=True, default='', verbose_name=_("Коммит"))
    started_at = models.DateTimeField(default=timezone.now, verbose_name=_("Начало"))
    until = models.DateTimeField(verbose_name=_("До"))
    ended_at = models.DateTimeField(null=True, blank=True, verbose_name=_("Снята"))
    outcome = models.CharField(
        max_length=20, choices=Outcome.choices, blank=True, default='', verbose_name=_("Исход"))
    held_recipients = models.IntegerField(default=0, verbose_name=_("Удержано получателей"))
    decision_deadline = models.DateTimeField(null=True, blank=True, verbose_name=_("Срок решения"))
    messages = models.JSONField(default=list, blank=True, verbose_name=_("Сообщения владельцу"))
    token = models.ForeignKey(
        McpToken, on_delete=models.SET_NULL, null=True, blank=True, related_name='pauses',
        verbose_name=_("Ключ"))

    class Meta:
        verbose_name = _("Пауза уведомлений")
        verbose_name_plural = _("Паузы уведомлений")
        ordering = ['-started_at']
        constraints = [
            # Не fields=['ended_at']: NULL в уникальном индексе считаются различными,
            # поэтому ограничение по самому столбцу не запрещало бы вторую активную паузу.
            models.UniqueConstraint(
                models.Value(1), name='ops_single_active_pause',
                condition=models.Q(ended_at__isnull=True)),
        ]

    def __str__(self):
        return f"#{self.pk} {self.reason[:40]}"

    def window(self):
        """Удерживаемое окно [started_at, ended_at + 1 мин); у активной паузы конец — None."""
        if self.ended_at is None:
            return self.started_at, None
        return self.started_at, self.ended_at + datetime.timedelta(minutes=PAUSE_WINDOW_SLACK_MIN)
