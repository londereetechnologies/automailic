"""Conversation visibility over HTTP: who may see, and act on, which conversation (Domain 14).

One rule, applied by every conversation- or mailbox-shaped route through
:class:`ConversationVisibility` (never re-implemented per route). The rule itself lives in
:mod:`automailic.visibility` (HTTP-free, so the tool layer applies the same one to agents).
For a caller resolved from the request:

* **No session** (trusted single-user localhost): everything in the tenant is visible,
  exactly as before this module existed.
* **org_admin** (a human session whose *live* ``User.roles`` holds it): the whole tenant.
* A **mail conversation** (``ConversationRecord.mailbox_id`` is a real mailbox) is visible
  when the caller may see that mailbox, or any mailbox holding a ``MailboxView`` of it (a
  Domain 10 fan-out copy). A caller may see a mailbox bound to its session
  (``AppSessionRecord.mailbox_ids``), one it owns (``Mailbox.user_id``), one it administers
  (the ``mailbox_admin:<id>`` role) or a shared mailbox it was granted
  (``SharedMailboxRecord.viewer_user_ids``). The same set gates the ``/api/mail/{mailbox_id}``
  reads.
* A **tenant-level conversation** on the ``__system__`` mailbox (chat, config chat, search)
  is visible to its owner, ``metadata["owner_user_id"]``, which the creating routes stamp.
  An unstamped one (older data, the CLI, system-created) belongs to the system mailbox's
  owner, the operator.
* **Bridge app / task tokens** act as the registering user, but only over their session-bound
  mailboxes (plus that user's own tenant-level chats) and never with org_admin reach.
* **Agents** see what their conversation's owner may see (``access_for_conversation``): a mail
  thread its own mailbox; a chat or search its owner's mailboxes.

Acting on a conversation (chat, approve, deny, start, view, pause, resume, mode, cancel,
upload, complete, skill activation) keeps the pre-existing session-to-mailbox binding
(``deps._require_mailbox_access``) on top of visibility. Visibility is read access; acting
*as* a mailbox still needs the session to be bound to it. So an org_admin reads every
thread but acts only where its session is bound, and a shared-mailbox viewer or
fan-out recipient reads without acting. The system mailbox binds nobody, so a tenant-level
chat has its own act rule (Wave 2, ``_require_chat_actor``): only the person it belongs to
(an unstamped one: a workspace manager; a bridge task token: its delegated conversation).

Changing the workspace's shared setup (tools, MCP servers, the model provider, branding,
backups, aggregate alert rules) needs a workspace manager — an org_admin or the workspace
owner (``require_workspace_manager``; the rule is ``automailic.visibility.is_workspace_manager``).

Status codes: direct access to a conversation (or mailbox) the caller may not see is **403**,
the convention of the pre-existing ``_require_mailbox_access`` guard, the bridge and the
plugin surface. A conversation that doesn't exist stays **404**. Conversation ids embed a
uuid4, so the 403/404 split does not make existence enumerable. Listings (conversations,
pending approvals, mailboxes, alerts, search) filter silently instead of failing.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any, TypeVar

from fastapi import HTTPException
from starlette.requests import HTTPConnection

from automailic.authz import ROLE_ORG_ADMIN, mailbox_admin_role
from automailic.domain import ConversationRecord
from automailic.persistence.base import PersistenceNotFoundError
from automailic.visibility import (  # noqa: F401 — OWNER_METADATA_KEY is re-exported for routes/tests
    OWNER_METADATA_KEY,
    SYSTEM_MAILBOX_ID,
    ConversationAccess,
    access_for_user,
    is_workspace_manager,
    live_roles,
    system_owner_id,
)

NOT_VISIBLE_DETAIL = "conversation is not accessible to this session"
# Same wording as the pre-existing ``_require_mailbox_access`` guard on the mail mutations.
MAILBOX_NOT_VISIBLE_DETAIL = "mailbox is not accessible to this session"
ORG_ADMIN_REQUIRED_DETAIL = "this requires the org_admin role"
MAILBOX_AUTHORITY_DETAIL = "only the mailbox's owner, one of its mailbox admins or an org_admin may manage its connection"
# Wave 2 — the workspace-manager gate and the tenant-level chat act rule.
WORKSPACE_MANAGER_DETAIL = "only an admin or the workspace owner can change this"
CHAT_OWNER_ONLY_DETAIL = "only the person this chat belongs to can act in it"
UNOWNED_CHAT_DETAIL = "only an admin or the workspace owner can act in this chat"

#: WebSocket close codes for a refused per-conversation socket (the 4000 + HTTP status idiom).
WS_UNAUTHENTICATED = 4401
WS_FORBIDDEN = 4403
WS_NOT_FOUND = 4404

T = TypeVar("T")


def _session(conn: HTTPConnection):
    return getattr(conn.state, "session_record", None)


async def attach_websocket_session(websocket: HTTPConnection, sessions, *, require_session: bool) -> int | None:
    """Mirror the HTTP ``session_gate`` for a WebSocket, which bypasses HTTP middleware.

    Stashes a valid session on ``websocket.state`` so ``get_tenant_id`` pins the tenant and
    visibility applies. Returns None to proceed, else the close code to refuse with:
    enforced mode without a valid session (4401), or a bridge app token (4403; no socket is
    on the app-token allowlist). Without a token, and outside enforced mode, it is a no-op."""
    from automailic.api._helpers import _read_session_token  # noqa: PLC0415
    from automailic.auth import AppAuthError, is_app_token  # noqa: PLC0415

    token = _read_session_token(websocket)  # type: ignore[arg-type]
    if not token:
        return WS_UNAUTHENTICATED if require_session else None
    if is_app_token(token):
        return WS_FORBIDDEN
    try:
        websocket.state.session_record = await sessions.validate(token)
    except AppAuthError:
        return WS_UNAUTHENTICATED if require_session else None
    return None


async def resolve_access(conn: HTTPConnection, tenant_id: str, persistence) -> ConversationAccess:
    """Resolve the caller's :class:`ConversationAccess`. ``tenant_id`` must already have been
    through ``deps.get_tenant_id`` (so a session's tenant is pinned before we get here)."""
    session = _session(conn)
    if session is None:
        return ConversationAccess(tenant_id=tenant_id, unrestricted=True)
    if session.app_id:
        # An app acts as its registering user over the session-bound mailboxes only (the
        # bridge gate keeps those in step with the user's own), never with org_admin reach.
        # A task token's conversation-qualified scopes also grant exactly that conversation:
        # the delegation is the grant, whoever owns the thread.
        from automailic.bridge.scopes import (  # noqa: PLC0415
            SCOPE_CONVERSATIONS_READ,
            SCOPE_FILES_READ,
            SCOPE_FILES_WRITE,
            SCOPE_MESSAGES_WRITE,
            qualifier_refs,
        )

        granted: set[str] = set()
        for scope in (SCOPE_CONVERSATIONS_READ, SCOPE_FILES_READ, SCOPE_FILES_WRITE, SCOPE_MESSAGES_WRITE):
            granted |= qualifier_refs(session.scopes, scope, "conversation") or set()
        return ConversationAccess(
            tenant_id=tenant_id,
            unrestricted=False,
            user_id=session.user_id,
            mailbox_ids=frozenset(set(session.mailbox_ids or []) - {SYSTEM_MAILBOX_ID}),
            system_owner_id=await system_owner_id(persistence, tenant_id),
            conversation_ids=frozenset(granted),
            persistence=persistence,
        )
    return await access_for_user(persistence, tenant_id, session.user_id, extra_mailbox_ids=session.mailbox_ids or [])


class ConversationVisibility:
    """The reusable visibility check the routes call, bound to the app's deps."""

    def __init__(self, deps) -> None:
        self._deps = deps

    @staticmethod
    def has_session(conn: HTTPConnection) -> bool:
        return _session(conn) is not None

    async def access(self, conn: HTTPConnection, tenant_id: str) -> ConversationAccess:
        cached = getattr(conn.state, "conversation_access", None)
        if isinstance(cached, ConversationAccess) and cached.tenant_id == tenant_id:
            return cached
        access = await resolve_access(conn, tenant_id, self._deps.async_persistence)
        conn.state.conversation_access = access
        return access

    async def require_visible(
        self,
        conn: HTTPConnection,
        tenant_id: str,
        conversation_id: str | None = None,
        *,
        conversation: ConversationRecord | None = None,
    ) -> ConversationRecord:
        """Load the conversation (404 if missing) and 403 unless the caller may see it."""
        if conversation is None:
            conversation = await self._deps.runtime.conversation_manager.get_conversation(tenant_id, conversation_id)
        if not await (await self.access(conn, tenant_id)).can_see(conversation):
            raise HTTPException(status_code=403, detail=NOT_VISIBLE_DETAIL)
        return conversation

    async def require_actionable(
        self,
        conn: HTTPConnection,
        tenant_id: str,
        conversation_id: str | None = None,
        *,
        conversation: ConversationRecord | None = None,
    ) -> ConversationRecord:
        """``require_visible`` plus the session-to-mailbox binding needed to act on it — and,
        for a tenant-level chat, being the person it belongs to (``_require_chat_actor``)."""
        conversation = await self.require_visible(conn, tenant_id, conversation_id, conversation=conversation)
        self._deps._require_mailbox_access(conn, conversation.mailbox_id)
        await self._require_chat_actor(conn, tenant_id, conversation)
        return conversation

    async def _require_chat_actor(self, conn: HTTPConnection, tenant_id: str, conversation: ConversationRecord) -> None:
        """--- Wave 2 — ONE check: who may ACT on a tenant-level (``__system__``) conversation.

        ``_require_mailbox_access`` never restricts the system mailbox, so on its own any
        caller who may *see* a chat (an org_admin sees them all) could post into it — and
        that chat's agent acts with its owner's sign-ins (per-user MCP tools). With a session:

        * a stamped chat (``metadata["owner_user_id"]``) — only that user (a bridge app acts as
          its registering user, so an app in its owner's own chat still works);
        * an unstamped one (older data, the CLI) — only a workspace manager (org_admin or the
          workspace owner; never an app token);
        * a bridge task token acts on the one conversation it was delegated (an explicit grant).

        An org_admin still *reads* every chat. The trusted host (no session) is unchanged.

        Owner decision (2026-09-26): admins act locally for now. Helping someone set up their
        automation is a plausible later exception; it would be an explicit, audited grant from
        that person, added here, never a blanket org_admin bypass."""
        if conversation.mailbox_id != SYSTEM_MAILBOX_ID:
            return
        session = _session(conn)
        if session is None:
            return
        if conversation.id in (await self.access(conn, tenant_id)).conversation_ids:
            return
        owner = conversation.metadata.get(OWNER_METADATA_KEY)
        if owner:
            if owner == session.user_id:
                return
            raise HTTPException(status_code=403, detail=CHAT_OWNER_ONLY_DETAIL)
        if not session.app_id and await is_workspace_manager(self._deps.async_persistence, tenant_id, session.user_id):
            return
        raise HTTPException(status_code=403, detail=UNOWNED_CHAT_DETAIL)

    async def require_actionable_if_session(self, conn: HTTPConnection, tenant_id: str, conversation_id: str) -> None:
        """``require_actionable`` for routes that never loaded the conversation themselves: a
        no-op without a session, so their trusted-host behaviour (and queries) stay as before."""
        if self.has_session(conn):
            await self.require_actionable(conn, tenant_id, conversation_id)

    async def require_mailbox_visible(self, conn: HTTPConnection, tenant_id: str, mailbox_id: str) -> ConversationAccess:
        """403 unless the caller may read ``mailbox_id``. Run it before touching the driver."""
        access = await self.access(conn, tenant_id)
        if not access.can_see_mailbox(mailbox_id):
            raise HTTPException(status_code=403, detail=MAILBOX_NOT_VISIBLE_DETAIL)
        return access

    async def require_mailbox_authority(self, conn: HTTPConnection, tenant_id: str, mailbox) -> None:
        """403 unless the caller may manage ``mailbox``'s connection (credentials, SSO): its
        owner (``Mailbox.user_id``), a ``mailbox_admin:<id>`` holder or an org_admin. Read
        live at call time — not the login-time session binding, which misses a mailbox
        connected after sign-in. The trusted host (no session) keeps its access; an app
        token never gets role reach."""
        session = _session(conn)
        if session is None or mailbox.user_id == session.user_id:
            return
        roles = [] if session.app_id else await live_roles(self._deps.async_persistence, tenant_id, session.user_id)
        if ROLE_ORG_ADMIN in roles or mailbox_admin_role(mailbox.id) in roles:
            return
        raise HTTPException(status_code=403, detail=MAILBOX_AUTHORITY_DETAIL)

    async def require_workspace_manager(self, conn: HTTPConnection, tenant_id: str) -> None:
        """403 unless the caller may change the workspace's shared setup: an org_admin (live
        roles) or the workspace owner (the system mailbox's owner). The trusted host (no
        session) keeps its access; an app token never qualifies. The rule itself:
        ``automailic.visibility.is_workspace_manager``."""
        session = _session(conn)
        if session is None:
            return
        if session.app_id or not await is_workspace_manager(self._deps.async_persistence, tenant_id, session.user_id):
            raise HTTPException(status_code=403, detail=WORKSPACE_MANAGER_DETAIL)

    async def require_org_admin(self, conn: HTTPConnection, tenant_id: str) -> None:
        """403 unless the session's user holds org_admin (live roles). The trusted host (no
        session) keeps its access; an app token never qualifies."""
        if self.has_session(conn) and not (await self.access(conn, tenant_id)).unrestricted:
            raise HTTPException(status_code=403, detail=ORG_ADMIN_REQUIRED_DETAIL)

    async def visible_summary(
        self, conn: HTTPConnection, tenant_id: str, summary: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        """A conversation summary attached to another payload, or None if the caller may not
        see that conversation (e.g. a canonical thread found by Message-ID in someone else's
        mailbox): as if no conversation existed yet."""
        if summary is None or await (await self.access(conn, tenant_id)).can_see_summary(summary):
            return summary
        return None

    async def visible_conversation_ids(self, conn: HTTPConnection, tenant_id: str, conversation_ids: Iterable[str]) -> set[str]:
        """The subset of ``conversation_ids`` the caller may see (missing ones are not)."""
        access = await self.access(conn, tenant_id)
        wanted = {cid for cid in conversation_ids if cid}
        if access.unrestricted:
            return wanted
        visible: set[str] = set()
        for cid in wanted:
            try:
                conversation = await self._deps.async_persistence.get_conversation(tenant_id, cid)
            except PersistenceNotFoundError:
                continue
            if await access.can_see(conversation):
                visible.add(cid)
        return visible

    async def filter_visible(
        self,
        conn: HTTPConnection,
        tenant_id: str,
        rows: Iterable[T],
        key: Callable[[T], ConversationRecord] = lambda row: row,  # type: ignore[assignment,return-value]
    ) -> list[T]:
        return await (await self.access(conn, tenant_id)).filter(rows, key)

    def owner_metadata(self, conn: HTTPConnection, mailbox) -> dict[str, str]:
        """The owner stamp for a new conversation on ``mailbox`` (tenant-level ones only)."""
        if mailbox.id != SYSTEM_MAILBOX_ID:
            return {}
        return {OWNER_METADATA_KEY: self._deps._actor_id(conn, mailbox)}
