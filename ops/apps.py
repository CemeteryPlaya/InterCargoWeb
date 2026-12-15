from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class OpsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'ops'
    verbose_name = _('Ops (MCP, ошибки)')

    def ready(self):
        from ops.mcp import load_tools
        load_tools()
