from django.contrib import admin
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.cache import add_never_cache_headers
from django.utils.translation import gettext_lazy as _

from .access import can_use_mcp
from .models import ErrorEvent, FixRequest, McpCallLog, McpToken, NotificationPause


class McpOnlyAdmin(admin.ModelAdmin):
    """Доступ — только can_use_mcp; права Django не учитываются."""

    def _allowed(self, request):
        return can_use_mcp(request.user)

    def has_module_permission(self, request):
        return self._allowed(request)

    def has_view_permission(self, request, obj=None):
        return self._allowed(request)

    def has_add_permission(self, request):
        return self._allowed(request)

    def has_change_permission(self, request, obj=None):
        return self._allowed(request)

    def has_delete_permission(self, request, obj=None):
        return self._allowed(request)


@admin.register(McpToken)
class McpTokenAdmin(McpOnlyAdmin):
    list_display = ('name', 'user', 'prefix', 'allow_actions', 'last_used_at', 'revoked_at')
    actions = ['revoke_tokens']

    def has_change_permission(self, request, obj=None):
        # Отзыв — только действием списка; существующий ключ не редактируется.
        return obj is None and self._allowed(request)

    def get_fields(self, request, obj=None):
        if obj is None:
            return ('name', 'allow_actions')
        return ('name', 'user', 'prefix', 'allow_actions', 'created_at', 'last_used_at', 'revoked_at')

    def get_readonly_fields(self, request, obj=None):
        if obj is None:
            return ()
        return ('name', 'user', 'prefix', 'allow_actions', 'created_at', 'last_used_at', 'revoked_at')

    def save_model(self, request, obj, form, change):
        if change:
            super().save_model(request, obj, form, change)
            return
        _token, raw = McpToken.issue(request.user, obj.name, obj.allow_actions, instance=obj)
        # Ключ не должен ехать в cookie сообщений: показываем его в самом ответе add.
        request._issued_mcp_key = raw

    def response_add(self, request, obj, post_url_continue=None):
        raw = getattr(request, '_issued_mcp_key', None)
        if raw is None:
            return super().response_add(request, obj, post_url_continue)
        context = dict(
            self.admin_site.each_context(request),
            title=_("Ключ MCP создан"), token=obj, raw_key=raw, opts=self.model._meta,
            changelist_url=reverse('admin:ops_mcptoken_changelist', current_app=self.admin_site.name))
        response = TemplateResponse(request, 'admin/ops/mcptoken/key_issued.html', context)
        add_never_cache_headers(response)
        response['Cache-Control'] = 'no-store'
        response.render()
        return response

    @admin.action(description=_("Отозвать выбранные ключи"))
    def revoke_tokens(self, request, queryset):
        n = queryset.filter(revoked_at__isnull=True).update(revoked_at=timezone.now())
        self.message_user(request, _("Отозвано ключей: %(n)d") % {'n': n})


@admin.register(McpCallLog)
class McpCallLogAdmin(McpOnlyAdmin):
    list_display = ('created_at', 'tool', 'token', 'ok', 'duration_ms')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class ResolvedFilter(admin.SimpleListFilter):
    title = _("Состояние")
    parameter_name = 'resolved'

    def lookups(self, request, model_admin):
        return [('open', _("Открытые")), ('resolved', _("Решённые"))]

    def queryset(self, request, queryset):
        if self.value() == 'open':
            return queryset.filter(resolved_at__isnull=True)
        if self.value() == 'resolved':
            return queryset.filter(resolved_at__isnull=False)
        return queryset


@admin.register(ErrorEvent)
class ErrorEventAdmin(McpOnlyAdmin):
    list_display = ('last_seen', 'process', 'exc_type', 'location', 'count', 'resolved_at')
    list_filter = (ResolvedFilter, 'process')
    actions = ['mark_resolved']

    def get_readonly_fields(self, request, obj=None):
        return [f.name for f in ErrorEvent._meta.fields
                if f.name not in ('resolved_at', 'ignored_at', 'id')]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.action(description=_("Пометить решёнными"))
    def mark_resolved(self, request, queryset):
        n = queryset.filter(resolved_at__isnull=True).update(resolved_at=timezone.now())
        self.message_user(request, _("Помечено решёнными: %(n)d") % {'n': n})


class ReadOnlyAdmin(McpOnlyAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(FixRequest)
class FixRequestAdmin(ReadOnlyAdmin):
    list_display = ('created_at', 'status', 'version', 'pr_url', 'informational')
    list_filter = ('status',)
    actions = ['close_requests']

    @admin.action(description=_("Закрыть выбранные (только «Только PR»)"))
    def close_requests(self, request, queryset):
        n = queryset.filter(status=FixRequest.Status.PR_ONLY).update(status=FixRequest.Status.CLOSED)
        self.message_user(request, _("Закрыто запросов: %(n)d") % {'n': n})


@admin.register(NotificationPause)
class NotificationPauseAdmin(ReadOnlyAdmin):
    list_display = ('started_at', 'until', 'ended_at', 'outcome', 'reason')
