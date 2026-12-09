"""Common text output limits for built-in tools."""


def truncate_output(text: str, limit: int, suffix: str = "") -> str:
    """Keep up to limit characters, adding suffix only if text was cut."""
    return text[:limit] + suffix if len(text) > limit else text
