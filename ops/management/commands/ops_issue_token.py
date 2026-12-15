from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from ops.access import can_use_mcp
from ops.models import McpToken


class Command(BaseCommand):
    help = "Выдаёт ключ MCP. В stdout печатается только сырой ключ (одна строка)."

    def add_arguments(self, parser):
        parser.add_argument('--user', required=True, help="Логин владельца ключа")
        parser.add_argument('--name', required=True, help="Название ключа")
        parser.add_argument('--allow-actions', action='store_true', dest='allow_actions')

    def handle(self, *args, **opts):
        User = get_user_model()
        user = User.objects.filter(username=opts['user']).first()
        if user is None:
            raise CommandError("Пользователь не найден.")
        if not can_use_mcp(user):
            raise CommandError("Пользователь не может использовать MCP.")
        token, raw = McpToken.issue(user, opts['name'], opts['allow_actions'])
        self.stderr.write(f"Ключ создан: {token.name} ({token.prefix}…)")
        self.stdout.write(raw)
