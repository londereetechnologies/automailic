"""Who may see which mailbox's mail and which conversation — the rule itself (Domain 14).

HTTP-free so every layer applies the same rule: ``automailic.api.visibility`` resolves it
for a request's session; the tool layer (``search_tools``, ``email_tools``) resolves it for
the conversation an agent works in. See ``automailic/api/visibility.py`` for the full rule
and the HTTP status-code convention.

* A **user** sees every conversation in the tenant if they hold ``org_admin`` (read live
  from ``User.roles``). Otherwise they see the mailboxes they own (``Mailbox.user_id``),
  administer (``mailbox_admin:<id>``) or were granted as a shared-mailbox viewer
  (``SharedMailboxRecord.viewer_user_ids``); a mail conversation in one of those, or with a
  Domain 10 fan-out ``MailboxView`` in one; and the tenant-level (``__system__``)
  conversations they own.
* A **tenant-level conversation**'s owner is ``metadata["owner_user_id"]``, stamped at
  creation; an unstamped one (older data, the CLI, system-created) belongs to the system
  mailbox's owner, the operator.
* An **agent** sees what its conversation's owner may see: a mail thread sees its own
  mailbox; a chat or search conversation sees its owner's mailboxes.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from automailic import authz
from automailic.domain import ConversationRecord
from automailic.persistence.base import PersistenceNotFoundError

logger = logging.getLogger(__name__)

SYSTEM_MAILBOX_ID = "__system__"

#: Conversation metadata key naming the user a tenant-level (``__system__``) conversation
#: belongs to. Stamped at creation by ``POST /api/conversations`` and ``POST /api/search``.
OWNER_METADATA_KEY = "owner_user_id"

# Shared-mailbox grants live where identity.InvitationService stores them (Domain 10 T-E.1):
# an index of ids at tenant scope, and one record per mailbox at its SHARED_MAILBOX_SCOPE_TYPE.
_SHARED_MAILBOX_INDEX_KEY = "_shared_mailbox_index"
_SHARED_MAILBOX_RECORD_KEY = "record"
_MAILBOX_ADMIN_PREFIX = authz.mailbox_admin_role("")

T = TypeVar("T")


@dataclass
class ConversationAccess:
    """What one principal (a user, an app, or an agent's conversation) may see in one tenant."""

    tenant_id: str
    unrestricted: bool
    user_id: str | None = None
    # Real (non-system) mailboxes whose mail and conversations the principal may see.
    mailbox_ids: frozenset[str] = frozenset()
    # Owner of tenant-level conversations that carry no owner stamp.
    system_owner_id: str | None = None
    # Explicit single-conversation grants (a bridge task token's ``…@conversation:<id>`` scopes).
    conversation_ids: frozenset[str] = frozenset()
    persistence: Any = field(default=None, repr=False)
    _view_granted: set[str] | None = field(default=None, repr=False)

    def can_see_mailbox(self, mailbox_id: str) -> bool:
        """Whether the principal may read a mailbox's mail."""
        return self.unrestricted or mailbox_id in self.mailbox_ids

    def _sees_by_record(self, conversation: ConversationRecord) -> bool:
        if self.unrestricted or conversation.id in self.conversation_ids:
            return True
        if conversation.mailbox_id == SYSTEM_MAILBOX_ID:
            owner = conversation.metadata.get(OWNER_METADATA_KEY) or self.system_owner_id
            return owner is not None and owner == self.user_id
        return conversation.mailbox_id in self.mailbox_ids

    def _may_have_view(self, conversation: ConversationRecord) -> bool:
        return conversation.mailbox_id != SYSTEM_MAILBOX_ID and bool(self.mailbox_ids)

    async def can_see(self, conversation: ConversationRecord) -> bool:
        if self._sees_by_record(conversation):
            return True
        if not self._may_have_view(conversation):
            return False
        views = await _safe_views(self.persistence.list_mailbox_views_by_conversation, self.tenant_id, conversation.id)
        return any(view.mailbox_id in self.mailbox_ids for view in views)

    async def can_see_summary(self, summary: dict[str, Any]) -> bool:
        """``can_see`` for a ``summarize_conversation`` dict; no query when its mailbox is visible."""
        if self.unrestricted:
            return True
        mailbox_id = summary.get("mailbox_id")
        if mailbox_id != SYSTEM_MAILBOX_ID and mailbox_id in self.mailbox_ids:
            return True
        try:
            conversation = await self.persistence.get_conversation(self.tenant_id, str(summary.get("conversation_id")))
        except PersistenceNotFoundError:
            return False
        return await self.can_see(conversation)

    async def filter(self, rows: Iterable[T], key: Callable[[T], ConversationRecord]) -> list[T]:
        rows = list(rows)
        if self.unrestricted:
            return rows
        visible: list[T] = []
        for row in rows:
            conversation = key(row)
            if self._sees_by_record(conversation):
                visible.append(row)
            elif self._may_have_view(conversation) and conversation.id in await self._view_granted_ids():
                visible.append(row)
        return visible

    async def _view_granted_ids(self) -> set[str]:
        """Ids of conversations with a fan-out view in a visible mailbox (listing path)."""
        if self._view_granted is None:
            granted: set[str] = set()
            for mailbox_id in sorted(self.mailbox_ids):
                views = await _safe_views(self.persistence.list_mailbox_views_by_mailbox, self.tenant_id, mailbox_id)
                granted.update(view.conversation_id for view in views)
            self._view_granted = granted
        return self._view_granted


async def _safe_views(method, tenant_id: str, ref: str) -> list:
    try:
        return list(await method(tenant_id, ref))
    except (AttributeError, NotImplementedError, PersistenceNotFoundError):
        return []


async def live_roles(persistence, tenant_id: str, user_id: str) -> list[str]:
    try:
        user = await persistence.get_user(tenant_id, user_id)
    except PersistenceNotFoundError:
        return []
    return list(user.roles or [])


async def owned_mailbox_ids(persistence, tenant_id: str, user_id: str) -> set[str]:
    return {mailbox.id for mailbox in await persistence.list_mailboxes(tenant_id, user_id=user_id)}


async def _config(persistence, tenant_id: str, key: str, *, scope_type: str, scope_id: str) -> Any:
    try:
        return await persistence.get_config(tenant_id, key, scope_type=scope_type, scope_id=scope_id)
    except PersistenceNotFoundError:
        return None


async def shared_viewer_mailbox_ids(persistence, tenant_id: str, user_id: str) -> set[str]:
    from automailic.identity import InvitationService  # noqa: PLC0415 - keep this module's imports light

    index = await _config(persistence, tenant_id, _SHARED_MAILBOX_INDEX_KEY, scope_type="tenant", scope_id=tenant_id)
    granted: set[str] = set()
    for mailbox_id in index or []:
        record = await _config(
            persistence,
            tenant_id,
            _SHARED_MAILBOX_RECORD_KEY,
            scope_type=InvitationService.SHARED_MAILBOX_SCOPE_TYPE,
            scope_id=str(mailbox_id),
        )
        if isinstance(record, dict) and user_id in (record.get("viewer_user_ids") or []):
            granted.add(str(mailbox_id))
    return granted


async def system_owner_id(persistence, tenant_id: str) -> str | None:
    try:
        return (await persistence.get_mailbox(tenant_id, SYSTEM_MAILBOX_ID)).user_id
    except PersistenceNotFoundError:
        return None


# --- Wave 2: the "workspace manager" rule (one place; api/visibility.py's
# ConversationVisibility.require_workspace_manager is its HTTP gate) ---------------------


async def workspace_owner_id(persistence, tenant_id: str) -> str | None:
    """The workspace owner: the system mailbox's owner (the operator) — or, before a system
    mailbox exists, the tenant's only user. None when neither can be told."""
    try:
        owner = await system_owner_id(persistence, tenant_id)
    except Exception:  # noqa: BLE001 - unknown → nobody (fail closed)
        return None
    if owner:
        return owner
    try:
        users = await persistence.list_users(tenant_id)
    except Exception:  # noqa: BLE001
        return None
    return users[0].id if len(users) == 1 else None


async def is_workspace_manager(persistence, tenant_id: str, user_id: str | None) -> bool:
    """May *user_id* change the workspace's shared setup (tools, MCP servers and their shared
    sign-ins, the model provider, branding, backups, aggregate alert rules)? An org_admin
    (live ``User.roles``) or the workspace owner. Callers handle sessions: the trusted host
    (no session) keeps its access, and an app token never qualifies."""
    if not user_id:
        return False
    try:
        if authz.ROLE_ORG_ADMIN in await live_roles(persistence, tenant_id, user_id):
            return True
    except Exception:  # noqa: BLE001 - a lookup failure grants nothing
        return False
    return user_id == await workspace_owner_id(persistence, tenant_id)


# --- end Wave 2 -----------------------------------------------------------------------


async def access_for_user(
    persistence, tenant_id: str, user_id: str, *, extra_mailbox_ids: Iterable[str] = ()
) -> ConversationAccess:
    """A user's visibility from live data. ``extra_mailbox_ids``: a session's bound mailboxes."""
    roles = await live_roles(persistence, tenant_id, user_id)
    if authz.ROLE_ORG_ADMIN in roles:
        return ConversationAccess(tenant_id=tenant_id, unrestricted=True, user_id=user_id, persistence=persistence)
    mailbox_ids = set(extra_mailbox_ids) | await owned_mailbox_ids(persistence, tenant_id, user_id)
    mailbox_ids |= {
        role[len(_MAILBOX_ADMIN_PREFIX):]
        for role in roles
        if role.startswith(_MAILBOX_ADMIN_PREFIX) and len(role) > len(_MAILBOX_ADMIN_PREFIX)
    }
    try:
        mailbox_ids |= await shared_viewer_mailbox_ids(persistence, tenant_id, user_id)
    except Exception:  # noqa: BLE001 - a grant lookup failure must fail closed, not error out
        logger.warning("visibility: shared-mailbox grant lookup failed", exc_info=True)
    mailbox_ids.discard(SYSTEM_MAILBOX_ID)
    return ConversationAccess(
        tenant_id=tenant_id,
        unrestricted=False,
        user_id=user_id,
        mailbox_ids=frozenset(mailbox_ids),
        system_owner_id=await system_owner_id(persistence, tenant_id),
        persistence=persistence,
    )


async def access_for_app_owner(persistence, tenant_id: str, user_id: str) -> ConversationAccess:
    """What a bridge app acting as ``user_id`` may see: that user's own mailboxes (what its app
    token is bound to) and their own tenant-level chats — never role reach (not even
    org_admin's). The HTTP layer resolves an app *session* the same way."""
    return ConversationAccess(
        tenant_id=tenant_id,
        unrestricted=False,
        user_id=user_id,
        mailbox_ids=frozenset(await owned_mailbox_ids(persistence, tenant_id, user_id) - {SYSTEM_MAILBOX_ID}),
        system_owner_id=await system_owner_id(persistence, tenant_id),
        persistence=persistence,
    )


async def conversation_owner_id(persistence, conversation: ConversationRecord) -> str | None:
    """The user a tenant-level conversation belongs to (owner stamp, else the operator)."""
    return conversation.metadata.get(OWNER_METADATA_KEY) or await system_owner_id(persistence, conversation.tenant_id)


async def access_for_conversation(persistence, conversation: ConversationRecord) -> ConversationAccess:
    """What an agent working in ``conversation`` may reach: a mail thread only its own
    mailbox; a tenant-level chat or search what its owner may see (nothing if ownerless)."""
    tenant_id = conversation.tenant_id
    if conversation.mailbox_id != SYSTEM_MAILBOX_ID:
        return ConversationAccess(
            tenant_id=tenant_id,
            unrestricted=False,
            mailbox_ids=frozenset({conversation.mailbox_id}),
            persistence=persistence,
        )
    owner = await conversation_owner_id(persistence, conversation)
    if owner is None:
        return ConversationAccess(tenant_id=tenant_id, unrestricted=False, persistence=persistence)
    return await access_for_user(persistence, tenant_id, owner)


async def access_for_tool_context(ctx) -> ConversationAccess | None:
    """``access_for_conversation`` for a ``ToolExecutionContext``'s conversation, or None when
    that conversation doesn't exist (a direct service call outside a conversation: tests,
    scripts). Every agent tool call runs inside an existing conversation."""
    try:
        conversation = await ctx.persistence.get_conversation(ctx.tenant_id, ctx.conversation_id)
    except PersistenceNotFoundError:
        return None
    return await access_for_conversation(ctx.persistence, conversation)
