"""User-configurable UI branding (theme colors + app name).

Stored per-tenant under the ``ui.branding`` config key. The chat UI renders from
these values as CSS variables, so the palette is configurable — including from
within a conversation via the ``config.set_branding`` agent tool.
"""

from __future__ import annotations

import re
from typing import Any

BRANDING_CONFIG_KEY = "ui.branding"

# Signal defaults (see the frontend token layer in frontend/src/index.css): cyan is the
# user's colour, on a graphite canvas. Tenants re-brand through config.set_branding; the
# defaults must look finished on their own.
DEFAULT_BRANDING: dict[str, str] = {
    "app_name": "Automailic",
    "accent": "#5ad1ff",
    "accent_contrast": "#0d1218",
    "user_bubble": "rgba(90, 209, 255, 0.14)",
    "user_bubble_text": "#e8ebef",
}

_COLOR_KEYS = {"accent", "accent_contrast", "user_bubble", "user_bubble_text"}
_TEXT_KEYS = {"app_name"}
_ALLOWED_KEYS = _COLOR_KEYS | _TEXT_KEYS

# Accept hex (#rgb/#rrggbb/#rrggbbaa), rgb()/rgba(), or a plain CSS color keyword.
# Values are written into CSS custom properties, so we reject anything else to
# avoid breaking out of the property value.
_COLOR_RE = re.compile(
    r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$"
    r"|^rgba?\([0-9.,%\s]+\)$"
    r"|^[a-zA-Z]{1,24}$"
)


def _valid(key: str, value: Any) -> bool:
    if not isinstance(value, str):
        return False
    cleaned = value.strip()
    if not cleaned:
        return False
    if key in _COLOR_KEYS:
        return bool(_COLOR_RE.match(cleaned))
    return len(cleaned) <= 64  # text keys


def sanitize_branding_update(update: Any) -> dict[str, str]:
    """Keep only known, well-formed branding fields from an arbitrary input."""
    if not isinstance(update, dict):
        return {}
    return {
        key: value.strip()
        for key, value in update.items()
        if key in _ALLOWED_KEYS and _valid(key, value)
    }


def merge_branding(stored: Any) -> dict[str, str]:
    """Merge stored branding over the defaults, dropping invalid fields."""
    merged = dict(DEFAULT_BRANDING)
    merged.update(sanitize_branding_update(stored))
    return merged
