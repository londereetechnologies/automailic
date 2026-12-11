"""Shared HTTP-API constants (split out of app.py to avoid an app<->routes cycle)."""

from __future__ import annotations

import logging

from automailic.html_email import (  # noqa: F401 — re-exported
    DEFAULT_REMOTE_IMAGE_MODE,
    MAIL_REMOTE_IMAGES_CONFIG_KEY,
    REMOTE_IMAGE_MODES,
)


logger = logging.getLogger(__name__)

SYSTEM_MAILBOX_ID = "__system__"
PLUGIN_EMBED_ORIGINS: list[str] = [
    "https://outlook.office.com",
    "https://outlook.office365.com",
    "https://mail.google.com",
    "http://localhost:3000",
    "http://localhost:5173",
    "http://localhost:8000",
]
SESSION_COOKIE_NAME = "ac_session"
CSRF_COOKIE_NAME = "ac_csrf"
CSRF_HEADER_NAME = "X-CSRF-Token"
_AUTH_EXEMPT_PREFIXES = (
    "/api/auth/",
    "/api/plugin/",
    "/api/mail/webhooks/",
    # --- mcp oauth --- the provider's redirect lands here in a popup: the route itself
    # requires the session (enforced mode) and answers a missing/expired/other-user session
    # with an HTML page instead of JSON 401 (api/routes/mcp_oauth.py).
    "/api/mcp/oauth/callback",
    # --- platform --- hosted cells: the platform surface carries its own operator credential
    # (api/routes/platform.py), and attestation evidence is public by design.
    "/api/platform/",
    "/api/attestation",
)
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
