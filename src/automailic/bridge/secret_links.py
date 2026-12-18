"""One-time links for entering a secret into automailic without it passing through Claude.

The admin console (a Claude Code session with ``admin:read``, docs/claude-admin-console.md) asks
for a link to a *pending* secure-input request: the model API key, a mailbox password, an
embedding key. The operator opens the link in their browser and types the value into automailic's
own page. Claude only learns that the value was set.

Rules:

* **Single use, short-lived.** A link expires after 15 minutes and dies once used. Only the
  SHA-256 of its nonce is stored, under ``bridge.secret_link.<hash>``, with no secret in it.
* **A person, never an app.** The page lives outside ``/api``, where the bridge gate refuses app
  tokens. In server mode (sessions required) it needs a signed-in browser session that may fulfil
  that request (``api.config_authority.require_secure_input_authority``). On the trusted local
  host, as for the rest of the API, no session is needed.
* **The value never echoes.** It is written through ``SetupService.provide_secure_input`` (or
  ``provide_secure_input_bundle``), never logged, and never repeated in a response.

HTTP-free: the routes live in ``api/routes/bridge.py``.
"""

from __future__ import annotations

import hashlib
import html
import secrets
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import parse_qs

from automailic.domain import utc_now
from automailic.persistence.base import PersistenceNotFoundError

LINK_TTL = timedelta(minutes=15)
MAX_FORM_BYTES = 16 * 1024
_KEY_PREFIX = "bridge.secret_link."
_FIELD_PREFIX = "field__"

#: Headers for every secret-entry page: never cached, never framed, nothing loaded, and the URL
#: (which carries the one-time nonce) never sent to another site. "same-origin", not
#: "no-referrer": under no-referrer browsers post the form with ``Origin: null``, which the
#: host/Origin guard refuses in every mode, so the secret could never be submitted.
PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
}


def _key(nonce: str) -> str:
    return _KEY_PREFIX + hashlib.sha256(nonce.encode("utf-8")).hexdigest()


async def create_link(
    persistence: Any,
    tenant_id: str,
    *,
    request_id: str,
    bundle_key: str | None,
    created_for: str | None,
    app_id: str | None,
    now: datetime | None = None,
) -> tuple[str, datetime]:
    """Store a new link for a pending request; returns ``(nonce, expires_at)``. Expired links of
    the tenant are pruned on the way."""
    now = now or utc_now()
    for key in await persistence.list_config_keys(tenant_id, prefix=_KEY_PREFIX):
        record = await persistence.get_config(tenant_id, key)
        if not isinstance(record, dict) or _expired(record, now):
            await persistence.delete_config(tenant_id, key)
    nonce = secrets.token_urlsafe(32)
    expires_at = now + LINK_TTL
    await persistence.set_config(
        tenant_id,
        _key(nonce),
        {
            "request_id": request_id,
            "bundle_key": bundle_key,
            "created_for": created_for,
            "app_id": app_id,
            "created_at": now.isoformat(),
            "expires_at": expires_at.isoformat(),
        },
    )
    return nonce, expires_at


def _expired(record: dict[str, Any], now: datetime) -> bool:
    try:
        return datetime.fromisoformat(str(record["expires_at"])) <= now
    except (KeyError, ValueError):
        return True


async def load_link(persistence: Any, tenant_id: str, nonce: str, *, now: datetime | None = None) -> dict[str, Any] | None:
    """The link's record, or ``None`` when it is unknown, used or expired (an expired one is removed)."""
    if not nonce or len(nonce) > 128:
        return None
    try:
        record = await persistence.get_config(tenant_id, _key(nonce))
    except PersistenceNotFoundError:
        return None
    if not isinstance(record, dict):
        return None
    if _expired(record, now or utc_now()):
        await persistence.delete_config(tenant_id, _key(nonce))
        return None
    return record


async def consume_link(persistence: Any, tenant_id: str, nonce: str) -> None:
    await persistence.delete_config(tenant_id, _key(nonce))


def pending_fields(requests: list[Any], record: dict[str, Any]) -> list[Any]:
    """The pending requests a link covers: its request, or every pending field of its bundle."""
    if record.get("bundle_key"):
        return [item for item in requests if item.bundle_key == record["bundle_key"]]
    return [item for item in requests if item.id == record.get("request_id")]


def parse_form(body: bytes) -> dict[str, str]:
    """The submitted values by field name (``field__<name>``), blank ones dropped."""
    parsed = parse_qs(body.decode("utf-8", errors="replace"), keep_blank_values=False, max_num_fields=32)
    values: dict[str, str] = {}
    for name, items in parsed.items():
        if name.startswith(_FIELD_PREFIX) and items and items[0].strip():
            values[name[len(_FIELD_PREFIX):]] = items[0]
    return values


# ---------------------------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------------------------

_STYLE = (
    "body{font:16px/1.5 system-ui,sans-serif;margin:0;background:#f6f7f9;color:#1d2433}"
    "main{max-width:32rem;margin:10vh auto;padding:2rem;background:#fff;border-radius:12px;"
    "box-shadow:0 1px 3px rgba(0,0,0,.12)}h1{font-size:1.25rem;margin:0 0 .5rem}"
    "label{display:block;font-weight:600;margin:1rem 0 .25rem}input{width:100%;box-sizing:border-box;"
    "padding:.6rem;font:inherit;border:1px solid #c5cbd6;border-radius:8px}button{margin-top:1.25rem;"
    "padding:.6rem 1.2rem;font:inherit;border:0;border-radius:8px;background:#1f5eff;color:#fff}"
    ".note{color:#5a6475;font-size:.9rem}"
    "@media (prefers-color-scheme:dark){body{background:#111418;color:#e6e9ef}main{background:#1b2027}"
    "input{background:#111418;color:#e6e9ef;border-color:#3a4250}.note{color:#9aa4b5}}"
)


def _page(title: str, body: str) -> str:
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<meta name='referrer' content='same-origin'><title>{html.escape(title)}</title>"
        f"<style>{_STYLE}</style></head><body><main>{body}</main></body></html>"
    )


def form_page(fields: list[Any]) -> str:
    inputs = "".join(
        f"<label for='f{index}'>{html.escape(item.description or item.field_name)}</label>"
        f"<input id='f{index}' name='{_FIELD_PREFIX}{html.escape(item.field_name)}' type='password' "
        "autocomplete='off' spellcheck='false' required>"
        for index, item in enumerate(fields)
    )
    return _page(
        "Enter a secret for automailic",
        "<h1>Enter a secret for automailic</h1>"
        "<p class='note'>What you type goes straight into automailic and is stored encrypted. It is not "
        "shown to Claude or to anyone else. This link works once and expires 15 minutes after it was made.</p>"
        f"<form method='post'>{inputs}<button type='submit'>Save</button></form>",
    )


def message_page(title: str, text: str) -> str:
    return _page(title, f"<h1>{html.escape(title)}</h1><p>{html.escape(text)}</p>")
