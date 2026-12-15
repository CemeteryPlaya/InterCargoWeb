from dataclasses import dataclass
from typing import Any, Callable


@dataclass
class ToolContext:
    token: Any
    user: Any
    request: Any = None


class ToolError(Exception):
    """Ожидаемая ошибка инструмента: текст уходит Claude как есть."""


@dataclass
class ToolSpec:
    name: str
    description: str
    input_schema: dict
    action: bool
    func: Callable


TOOLS: dict[str, ToolSpec] = {}


def tool(name, description, input_schema, action=False):
    def decorator(func):
        TOOLS[name] = ToolSpec(name, description, input_schema, action, func)
        return func
    return decorator
