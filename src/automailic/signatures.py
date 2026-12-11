"""Per-mailbox outbound signatures (T05.A1).

A signature is a small text + HTML block appended to agent-sent mail. It is stored
per mailbox under a single tenant-level config dict and injected at the
``OutboundMessage`` build sites in ``email_tools``. Injection is **idempotent** —
re-applying to a body that already carries the signature is a no-op — so quoted
reply chains don't accumulate duplicate blocks.

The helpers here are pure so they can be unit-tested without a mailbox or driver;
the config read/write lives behind ``get_signature`` / ``set_signature``.
"""

from __future__ import annotations

import html
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:  # avoid an import cycle with persistence at runtime
    from automailic.persistence.base import AsyncPersistenceDriver

# Tenant-level config dict: {mailbox_id: {"text": str, "html": str | None}}.
SIGNATURE_CONFIG_KEY = "email.signatures"

# Marker attribute on the HTML signature wrapper. Its presence means "already
# signed" — the idempotency guard for the HTML part.
SIGNATURE_HTML_MARKER = "data-automailic-signature"
# Drafts signed before the rename carry the old marker; they are already signed too.
_SIGNATURE_HTML_MARKERS = (SIGNATURE_HTML_MARKER, "data-autocomms-signature")

# RFC 3676 signature separator for the plain-text part.
TEXT_SIGNATURE_SEPARATOR = "\n\n-- \n"


class Signature(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = ""
    html: str | None = None

    def is_empty(self) -> bool:
        return not (self.text.strip() or (self.html or "").strip())


def _text_to_html(text: str) -> str:
    """Minimal escaped-paragraph rendering for a text-only signature."""
    escaped = html.escape(text).replace("\n", "<br />")
    return f"<div>{escaped}</div>"


def apply_signature(
    text_body: str | None,
    html_body: str | None,
    signature: Signature | None,
) -> tuple[str | None, str | None]:
    """Append *signature* to the text and HTML bodies, idempotently.

    - Text: appended after an RFC 3676 ``-- `` separator, unless the signature
      text is already present in the body.
    - HTML: appended inside a ``data-automailic-signature`` wrapper, unless that
      marker is already present in the body.
    Bodies that are ``None`` are left ``None``.
    """
    if signature is None or signature.is_empty():
        return text_body, html_body

    new_text = text_body
    if signature.text.strip() and (text_body is None or signature.text not in text_body):
        new_text = f"{text_body or ''}{TEXT_SIGNATURE_SEPARATOR}{signature.text}"

    new_html = html_body
    if html_body is not None and not any(marker in html_body for marker in _SIGNATURE_HTML_MARKERS):
        sig_html = signature.html if (signature.html or "").strip() else _text_to_html(signature.text)
        # The signature HTML can come from a tool argument or a rule default, i.e. from
        # agent output an inbound email may have steered: reduce it to the same
        # allowlist used for compose drafts so it can't smuggle scripts, forms, tracking
        # iframes or javascript: links into every outgoing message.
        from automailic.html_email import sanitize_html  # noqa: PLC0415 - avoid import cycle

        sig_html = sanitize_html(sig_html, allow_style=True, allow_data_images=True)
        new_html = f'{html_body}<div {SIGNATURE_HTML_MARKER}="1">{sig_html}</div>'

    return new_text, new_html


async def get_signature(
    persistence: "AsyncPersistenceDriver", tenant_id: str, mailbox_id: str
) -> Signature | None:
    """Return the configured signature for *mailbox_id*, or ``None`` if unset."""
    stored = await persistence.get_config(tenant_id, SIGNATURE_CONFIG_KEY)
    if not stored:
        return None
    entry = stored.get(mailbox_id)
    if not entry:
        return None
    return Signature.model_validate(entry)


async def set_signature(
    persistence: "AsyncPersistenceDriver",
    tenant_id: str,
    mailbox_id: str,
    signature: Signature,
) -> Signature:
    """Persist *signature* for *mailbox_id* (merges into the tenant dict)."""
    stored = dict(await persistence.get_config(tenant_id, SIGNATURE_CONFIG_KEY) or {})
    stored[mailbox_id] = signature.model_dump(mode="json")
    await persistence.set_config(tenant_id, SIGNATURE_CONFIG_KEY, stored)
    return signature
