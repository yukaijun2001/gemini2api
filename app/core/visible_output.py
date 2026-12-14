"""Test for visible output without stripping or rewriting legitimate text."""

from unicodedata import category


def has_visible_text(value: object) -> bool:
    """Whitespace, controls and invisible formatting alone are not an answer."""
    if not isinstance(value, str):
        return False
    return any(
        not char.isspace()
        and category(char) not in ("Cc", "Cf", "Cs")
        and char not in "\u034f\u115f\u1160\u2800\u3164\uffa0"
        and not "\ufe00" <= char <= "\ufe0f"
        and not "\U000e0100" <= char <= "\U000e01ef"
        for char in value
    )
