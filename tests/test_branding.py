from __future__ import annotations

from automailic.branding import DEFAULT_BRANDING, merge_branding, sanitize_branding_update


def test_merge_branding_returns_defaults_for_empty() -> None:
    assert merge_branding(None) == DEFAULT_BRANDING
    assert merge_branding({}) == DEFAULT_BRANDING


def test_merge_branding_overlays_valid_fields() -> None:
    merged = merge_branding({"accent": "#ff0000", "app_name": "Acme Mail"})
    assert merged["accent"] == "#ff0000"
    assert merged["app_name"] == "Acme Mail"
    # untouched fields keep defaults
    assert merged["user_bubble"] == DEFAULT_BRANDING["user_bubble"]


def test_sanitize_rejects_invalid_colors_and_unknown_keys() -> None:
    cleaned = sanitize_branding_update(
        {
            "accent": "red",  # css keyword ok
            "user_bubble": "rgba(10, 20, 30, 0.5)",  # rgba ok
            "accent_contrast": "javascript:alert(1)",  # rejected (not a color)
            "evil": "#000000",  # unknown key dropped
        }
    )
    assert cleaned == {"accent": "red", "user_bubble": "rgba(10, 20, 30, 0.5)"}


def test_sanitize_blocks_css_breakout_attempt() -> None:
    # A value trying to escape the CSS custom-property must be rejected.
    assert sanitize_branding_update({"accent": "#000; background: url(x)"}) == {}
