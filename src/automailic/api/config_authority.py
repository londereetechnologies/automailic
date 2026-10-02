"""Who may change what through the config routes (Wave 2) — the per-target checks.

The plain "workspace manager" gate (tools, MCP servers, the model provider, branding,
backups, aggregate alert rules) is ``ConversationVisibility.require_workspace_manager``
(automailic/api/visibility.py; the rule is ``automailic.visibility.is_workspace_manager``).
The two checks here depend on *what* a request would touch:

* **Mailbox setup** (``POST /api/config/mailboxes/{id}`` and its ``/api/setup`` alias): live
  authority over the mailbox the setup service would actually configure (the system or an
  unknown id resolves to the tenant's real mailbox) — its owner, a mailbox admin or an
  org_admin. With no real mailbox yet the call creates the tenant's first one: a workspace
  manager.
* **Secure inputs** (``/api/config/secure-input/{id}``, ``/api/setup/secure-input-requests/{id}``,
  ``/api/setup/secure-input-bundles/{key}``): whoever fulfils a request must be allowed to act
  on the conversation that raised it, and — by what it stores — hold mailbox authority (a
  mailbox credential) or be a workspace manager (a tool / MCP / model-provider secret).

All of them are no-ops for the trusted host (no session), exactly as before.
"""

from __future__ import annotations

from typing import Any

from starlette.requests import HTTPConnection

from automailic.persistence.base import PersistenceNotFoundError
from automailic.visibility import SYSTEM_MAILBOX_ID

MAILBOX_BUNDLE_PREFIX = "secure_input.bundle.mailbox."


async def require_mailbox_setup_authority(visibility: Any, deps: Any, conn: HTTPConnection, tenant_id: str, mailbox_id: str) -> None:
    """403 unless the caller may configure the mailbox ``mailbox_id`` resolves to."""
    if not visibility.has_session(conn):
        return
    setup = deps.get_runtime(conn).setup_service
    try:
        target = await setup._real_mailbox(tenant_id, None if mailbox_id == SYSTEM_MAILBOX_ID else mailbox_id)
    except PersistenceNotFoundError:
        target = None
    if target is not None:
        await visibility.require_mailbox_authority(conn, tenant_id, target)
    else:
        await visibility.require_workspace_manager(conn, tenant_id)


def _mailbox_target(record: Any) -> str | None:
    """The mailbox a secure-input request's secret belongs to, if it is a mailbox credential."""
    metadata = record.metadata if isinstance(getattr(record, "metadata", None), dict) else {}
    mailbox_id = metadata.get("mailbox_id")
    if isinstance(mailbox_id, str) and mailbox_id:
        return mailbox_id
    bundle_key = getattr(record, "bundle_key", None) or ""
    if bundle_key.startswith(MAILBOX_BUNDLE_PREFIX):
        return bundle_key[len(MAILBOX_BUNDLE_PREFIX):] or None
    return None


async def require_secure_input_authority(
    visibility: Any,
    deps: Any,
    conn: HTTPConnection,
    tenant_id: str,
    *,
    request_id: str | None = None,
    bundle_key: str | None = None,
) -> None:
    """403 unless the caller may fulfil the secure-input request (or every pending request of
    the bundle). Unknown ids pass through so the service answers them as before."""
    if not visibility.has_session(conn):
        return
    setup = deps.get_runtime(conn).setup_service
    if request_id is not None:
        try:
            records = [await setup._get_secure_input_request(tenant_id, request_id)]
        except PersistenceNotFoundError:
            return
    else:
        records = [record for record in await setup.list_secure_input_requests(tenant_id) if record.bundle_key == bundle_key]
        if not records:
            return
    conversations: set[str] = set()
    workspace_checked = False
    for record in records:
        conversation_id = getattr(record, "conversation_id", None)
        if conversation_id and conversation_id not in conversations:
            conversations.add(conversation_id)
            try:
                await visibility.require_actionable(conn, tenant_id, conversation_id)
            except PersistenceNotFoundError:
                pass  # the conversation is gone; what the secret is for still decides
        mailbox_id = _mailbox_target(record)
        if mailbox_id is not None:
            try:
                mailbox = await deps.async_persistence.get_mailbox(tenant_id, mailbox_id)
            except PersistenceNotFoundError:
                mailbox = None
            if mailbox is not None and mailbox.id != SYSTEM_MAILBOX_ID:
                await visibility.require_mailbox_authority(conn, tenant_id, mailbox)
                continue
        if not workspace_checked:
            await visibility.require_workspace_manager(conn, tenant_id)
            workspace_checked = True
