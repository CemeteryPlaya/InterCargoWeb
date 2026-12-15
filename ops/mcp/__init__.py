def load_tools():
    """Импортирует модули с инструментами, чтобы они попали в реестр."""
    from ops.mcp import tools_actions, tools_read  # noqa: F401
