"""Canonical email identity and conversation resolution helpers.

Also provides the **metadata message-class classifier** (Domain 10, T-A.1):
``classify_message_class`` derives a ``MessageClass`` from headers and owned-domain
context — no content or LLM access. See ``classify_message_class`` docstring for
the full decision tree.
Also hosts ``InvitationService`` (Domain 10 T-E.1): multi-user onboarding,
invitation lifecycle, personal mailbox provisioning, and shared-address mapping.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from email import policy
from email.parser import Parser
from email.utils import getaddresses
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from automailic.domain import MessageClass

MESSAGE_ID_TOKEN_RE = re.compile(r"<([^<>]+)>|([^\s<>]+@[^\s<>]+)")
SUBJECT_REPLY_PREFIX_RE = re.compile(r"^(?:(?:re|fw|fwd)\s*:\s*)+", re.IGNORECASE)


class IdentityConfidence(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class ThreadingHeaders(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_id: str
    in_reply_to: str | None = None
    references: tuple[str, ...] = Field(default_factory=tuple)
    subject: str = ""
    participants: frozenset[str] = Field(default_factory=frozenset)
    provider_thread_id: str | None = None


class ConversationResolution(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation_id: str
    root_message_id: str
    confidence: IdentityConfidence
    provisional: bool = False
    matched_by: str


@dataclass(frozen=True)
class SubjectMatchCandidate:
    conversation_id: str
    normalized_subject: str
    participants: frozenset[str]


@dataclass(frozen=True)
class ParentConversationRef:
    conversation_id: str
    root_message_id: str | None = None


def normalize_message_id(raw_message_id: str) -> str:
    normalized = raw_message_id.strip().strip("<>").lower()
    if "@" not in normalized:
        raise ValueError(f"invalid Message-ID: {raw_message_id!r}")
    return normalized


def extract_message_ids(header_value: str | None) -> tuple[str, ...]:
    if not header_value:
        return ()

    values: list[str] = []
    for bracketed, bare in MESSAGE_ID_TOKEN_RE.findall(header_value):
        token = bracketed or bare
        if not token:
            continue
        try:
            values.append(normalize_message_id(token))
        except ValueError:
            continue
    return tuple(values)


def normalize_subject(subject: str) -> str:
    cleaned = SUBJECT_REPLY_PREFIX_RE.sub("", subject or "")
    return " ".join(cleaned.split()).strip().lower()


def parse_threading_headers(headers: Mapping[str, str] | str) -> ThreadingHeaders:
    if isinstance(headers, str):
        parsed = Parser(policy=policy.default).parsestr(headers)
        source: Mapping[str, str] = dict(parsed.items())
    else:
        source = headers

    message_id_header = source.get("Message-ID") or source.get("Message-Id")
    if not message_id_header:
        raise ValueError("missing Message-ID header")

    message_id = normalize_message_id(message_id_header)
    in_reply_to_values = extract_message_ids(source.get("In-Reply-To"))
    references = extract_message_ids(source.get("References"))
    participants = {
        address.lower()
        for _, address in getaddresses(
            [source.get("From", ""), source.get("To", ""), source.get("Cc", "")]
        )
        if address
    }
    provider_thread_id = (
        source.get("X-GM-THRID")
        or source.get("Thread-Index")
        or source.get("Thread-Topic")
    )

    return ThreadingHeaders(
        message_id=message_id,
        in_reply_to=in_reply_to_values[0] if in_reply_to_values else None,
        references=references,
        subject=source.get("Subject", ""),
        participants=frozenset(participants),
        provider_thread_id=provider_thread_id,
    )


def derive_conversation_id(root_message_id: str) -> str:
    normalized_root = normalize_message_id(root_message_id)
    digest = hashlib.sha256(normalized_root.encode("utf-8")).hexdigest()[:24]
    return f"conv_{digest}"


def compute_conversation_id(
    message: ThreadingHeaders,
    *,
    parent_lookup: Callable[[str], ParentConversationRef | None] | None = None,
    subject_candidates: Iterable[SubjectMatchCandidate] | None = None,
) -> ConversationResolution:
    # Key on the oldest *known* ancestor we already hold — never on a raw reference
    # we've never seen. Reference-prepending clients stuff a shared id at the head of
    # every thread's References; trusting it (the old ``references[0]`` path) collapses
    # all mail with that server into one conversation. ``parent_lookup`` resolves only
    # ids we've actually stored, so an unknown prepended root simply doesn't match.
    # References are ordered oldest→newest; In-Reply-To is the direct parent.
    ancestors: list[str] = list(message.references)
    if message.in_reply_to and message.in_reply_to not in ancestors:
        ancestors.append(message.in_reply_to)
    if parent_lookup:
        for ancestor_id in ancestors:  # oldest first
            parent = parent_lookup(ancestor_id)
            if parent is not None:
                return ConversationResolution(
                    conversation_id=parent.conversation_id,
                    root_message_id=parent.root_message_id or ancestor_id,
                    confidence=IdentityConfidence.MEDIUM,
                    matched_by=(
                        "in_reply_to_parent" if ancestor_id == message.in_reply_to else "references_known"
                    ),
                )

    if message.in_reply_to:
        # We have a direct parent ref but don't hold it yet. Key provisionally on the
        # In-Reply-To id (the direct parent only — not the polluted References chain),
        # so a sibling reply still groups once the parent lands / thread is completed.
        return ConversationResolution(
            conversation_id=derive_conversation_id(message.in_reply_to),
            root_message_id=message.in_reply_to,
            confidence=IdentityConfidence.MEDIUM,
            provisional=True,
            matched_by="in_reply_to_orphan",
        )

    normalized_subject = normalize_subject(message.subject)
    if normalized_subject and subject_candidates:
        participant_set = set(message.participants)
        for candidate in subject_candidates:
            if candidate.normalized_subject != normalized_subject:
                continue
            if participant_set & set(candidate.participants):
                return ConversationResolution(
                    conversation_id=candidate.conversation_id,
                    root_message_id=message.message_id,
                    confidence=IdentityConfidence.LOW,
                    provisional=True,
                    matched_by="subject_participants",
                )

    return ConversationResolution(
        conversation_id=derive_conversation_id(message.message_id),
        root_message_id=message.message_id,
        confidence=IdentityConfidence.HIGH,
        matched_by="message_id",
    )


def make_synthetic_message_id(headers: Mapping[str, str], body: str) -> str:
    canonical_bits = [headers.get("From", ""), headers.get("To", ""), headers.get("Subject", ""), body]
    digest = hashlib.sha256("\n".join(canonical_bits).encode("utf-8")).hexdigest()[:24]
    # The domain predates the rename and stays: the id keys stored conversations, so changing it
    # would split threads already ingested.
    return f"synthetic-{digest}@autocomms.local"


def content_fingerprint(body: str) -> str:
    return hashlib.sha256(body.strip().encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Domain 10 T-A.1 — Metadata message-class classifier
# ---------------------------------------------------------------------------

# Versioned classifier ID used as the cache key in ``message.metadata["classifiers_run"]``.
# Bump the suffix if the classification logic changes to invalidate existing cache entries.
METADATA_CLASSIFIER_VERSION = "metadata_class_v1"

# Well-known auto-reply / service-account header values that flag a SYSTEM message.
_AUTO_SUBMITTED_SYSTEM = frozenset({"auto-replied", "auto-generated", "auto-notify", "auto-replied-to"})
# Header values that indicate a *non* auto message (RFC 3834).
_AUTO_SUBMITTED_NO = frozenset({"no"})

# Patterns often found in service / noreply From addresses.
_NOREPLY_RE = re.compile(
    r"(?:^|[\+\.\-])(?:no[\-\.]?reply|noreply|notifications?|donotreply|mailer[\-\.]?daemon"
    r"|postmaster|bounce|mailer[\-\.]?no[\-\.]?reply)",
    re.IGNORECASE,
)


def _domain_of(address: str) -> str:
    """Return the lower-cased domain part of an email address, or '' if none."""
    address = address.strip().lower()
    at = address.rfind("@")
    return address[at + 1:] if at >= 0 else ""


def _is_owned_address(address: str, owned_domains: frozenset[str]) -> bool:
    """True when *address* belongs to one of the tenant's owned domains."""
    return _domain_of(address) in owned_domains


def _looks_like_dl_or_shared(address: str, dl_addresses: frozenset[str]) -> bool:
    """True when *address* matches a known DL / shared-mailbox address."""
    return address.strip().lower() in dl_addresses


def _is_service_sender(from_lower: str, headers: Mapping[str, str]) -> bool:
    """Heuristic: is this an automated / service-account message (not a human)?

    Signals checked (in order):
    1. ``Auto-Submitted`` header — values other than "no" indicate auto-generation
       (RFC 3834).
    2. ``Precedence`` header is ``bulk`` / ``list`` / ``junk`` (mailer convention).
    3. The (already-parsed) sender address matches noreply / service-account patterns.
    """
    auto_submitted = (headers.get("Auto-Submitted") or "").strip().lower()
    if auto_submitted and auto_submitted not in _AUTO_SUBMITTED_NO:
        return True
    precedence = (headers.get("Precedence") or "").strip().lower()
    if precedence in {"bulk", "list", "junk"}:
        return True
    return bool(_NOREPLY_RE.search(from_lower))


def classify_message_class(
    *,
    from_address: str,
    to: list[str],
    cc: list[str],
    headers: Mapping[str, str],
    owned_domains: frozenset[str],
    dl_addresses: frozenset[str] | None = None,
    sent_message_ids: frozenset[str] | None = None,
    in_reply_to: str | None = None,
) -> "MessageClass":
    """Classify a message into a ``MessageClass`` from metadata only (no content / LLM).

    Domain 10 §3 + T-A.1. This is the *absolute* class stored on the canonical
    message. ``PERSONAL_INBOUND`` is viewer-relative and must NOT be stored here —
    it is derived by callers per viewing context.

    Decision tree (SYSTEM* per the taxonomy means an *internal* service account; an
    external automated/bulk/noreply sender stays INBOUND and is suppressed via user
    rules, not classification — the service-account registry is deferred):
    1. An automated reply whose ``In-Reply-To`` is one of our own sent messages →
       SYSTEM_INBOUND (the reverberation/echo signal), whatever the sender domain.
    2. Owned sender + service-account signal → SYSTEM (recipients all owned) or
       SYSTEM_OUTBOUND (an external recipient).
    3. Owned sender (human) → INTERNAL (recipients all owned) or OUTBOUND.
    4. External sender → INBOUND.

    ``owned_domains`` must be lower-cased. ``dl_addresses`` is a set of known DL /
    shared-mailbox addresses (lower-cased); when the sole explicit recipient is a DL
    address the message is still INBOUND (not PERSONAL_INBOUND — that's viewer-relative).
    ``sent_message_ids`` is the tenant's set of sent Message-IDs; used for the
    auto-reply (echo) detection via ``In-Reply-To``.
    """
    from automailic.domain import MessageClass

    from_lower = from_address.strip().lower()
    recipients = [a.strip().lower() for a in (*to, *cc) if a.strip()]
    service_sender = _is_service_sender(from_lower, headers)

    # 1. Echo of our own automation → SYSTEM_INBOUND (any sender domain).
    if (
        service_sender
        and in_reply_to
        and sent_message_ids is not None
        and in_reply_to.strip().strip("<>").lower() in sent_message_ids
    ):
        return MessageClass.SYSTEM_INBOUND

    sender_owned = _is_owned_address(from_lower, owned_domains)
    all_recipients_owned = (
        all(_is_owned_address(r, owned_domains) for r in recipients) if recipients else True
    )

    # 2. Internal service account → SYSTEM family.
    if sender_owned and service_sender:
        return MessageClass.SYSTEM if all_recipients_owned else MessageClass.SYSTEM_OUTBOUND

    # 3. Internal human sender.
    if sender_owned:
        return MessageClass.INTERNAL if all_recipients_owned else MessageClass.OUTBOUND

    # 4. External sender → INBOUND.
    return MessageClass.INBOUND


def cached_message_class(
    message_metadata: dict,
) -> "MessageClass | None":
    """Return the cached ``MessageClass`` from a message's metadata, if present.

    The metadata classifier stores its output as a tag of the form
    ``"class:<value>"`` and records ``METADATA_CLASSIFIER_VERSION`` in
    ``classifiers_run``. This helper extracts it.
    """
    from automailic.domain import MessageClass

    if METADATA_CLASSIFIER_VERSION not in message_metadata.get("classifiers_run", []):
        return None
    for tag in message_metadata.get("message_class_tags", []):
        try:
            return MessageClass(tag)
        except ValueError:
            continue
    return None


def apply_metadata_classifier(
    *,
    from_address: str,
    to: list[str],
    cc: list[str],
    headers: Mapping[str, str],
    owned_domains: frozenset[str],
    dl_addresses: frozenset[str] | None = None,
    sent_message_ids: frozenset[str] | None = None,
    in_reply_to: str | None = None,
    existing_metadata: dict,
) -> tuple["MessageClass", dict]:
    """Run the metadata classifier and return ``(class, updated_metadata)``.

    Idempotent: if the cached result is already present in ``existing_metadata``
    (``METADATA_CLASSIFIER_VERSION`` in ``classifiers_run``), returns the cached
    value and the original metadata unchanged.

    The result is stored in ``metadata["message_class_tags"]`` (a single-element
    list so it can be queried like a tag list) and ``METADATA_CLASSIFIER_VERSION``
    is added to ``metadata["classifiers_run"]``.
    """
    cached = cached_message_class(existing_metadata)
    if cached is not None:
        return cached, existing_metadata

    message_class = classify_message_class(
        from_address=from_address,
        to=to,
        cc=cc,
        headers=headers,
        owned_domains=owned_domains,
        dl_addresses=dl_addresses,
        sent_message_ids=sent_message_ids,
        in_reply_to=in_reply_to,
    )

    already_run: list[str] = list(existing_metadata.get("classifiers_run", []))
    if METADATA_CLASSIFIER_VERSION not in already_run:
        already_run = sorted([*already_run, METADATA_CLASSIFIER_VERSION])

    updated_metadata = {
        **existing_metadata,
        "classifiers_run": already_run,
        "message_class_tags": [message_class.value],
    }
    return message_class, updated_metadata
# Domain 10 T-E.1 — InvitationService
# ---------------------------------------------------------------------------


class InvitationError(Exception):
    """Base for invitation-related errors."""


class InvitationNotFoundError(InvitationError):
    """Raised when an invitation token or ID cannot be resolved."""


class InvitationAlreadyUsedError(InvitationError):
    """Raised when attempting to accept a non-pending invitation."""


class InvitationExpiredError(InvitationError):
    """Raised when the invitation's TTL has elapsed."""


class InsufficientPermissionsError(InvitationError):
    """Raised when the acting user lacks the required standing role."""


class InvitationService:
    """Multi-user onboarding: invitation lifecycle + shared-address mapping.

    All write operations that affect the org (invite, revoke, register shared
    mailbox, set default responder) require the acting user to hold the
    ``org_admin`` role (from ``authz.ROLE_ORG_ADMIN``).  Personal mailbox
    provisioning is performed by the service itself during ``accept_invitation``
    and does not require admin privileges from the accepting user.

    Persistence contract
    --------------------
    The service stores ``InvitationRecord`` and ``SharedMailboxRecord`` in the
    persistence driver's ``config_entries`` table under well-known keys.  This
    avoids requiring schema migrations for these tables (Lane A will add
    dedicated tables when Group/Membership land).  Keys:

    - Invitations:  scope_type="invitation", scope_id=<invitation_id>,
                    key="record"
    - Shared mailboxes: scope_type="shared_mailbox", scope_id=<mailbox_id>,
                        key="record"
    """

    INVITATION_SCOPE_TYPE = "invitation"
    SHARED_MAILBOX_SCOPE_TYPE = "shared_mailbox"
    # Default invitation TTL.
    DEFAULT_TTL_HOURS = 72

    def __init__(self, persistence: Any) -> None:
        # Accepts either a sync PersistenceDriver or an async one; the service
        # calls methods directly (callers are responsible for running in an
        # appropriate context).
        self._db = persistence

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _require_org_admin(self, actor_roles: list[str]) -> None:
        from automailic.authz import ROLE_ORG_ADMIN  # local to avoid circular import

        if ROLE_ORG_ADMIN not in actor_roles:
            raise InsufficientPermissionsError(
                "org_admin role is required to perform this operation"
            )

    def _save_invitation(self, invitation: "InvitationRecord") -> "InvitationRecord":
        self._db.set_config(
            invitation.tenant_id,
            "record",
            invitation.model_dump(mode="json"),
            scope_type=self.INVITATION_SCOPE_TYPE,
            scope_id=invitation.id,
        )
        return invitation

    def _load_invitation_by_id(self, tenant_id: str, invitation_id: str) -> "InvitationRecord":
        from automailic.domain import InvitationRecord as _IR

        raw = self._db.get_config(
            tenant_id,
            "record",
            scope_type=self.INVITATION_SCOPE_TYPE,
            scope_id=invitation_id,
        )
        if raw is None:
            raise InvitationNotFoundError(invitation_id)
        return _IR.model_validate(raw)

    def _find_invitation_by_token(
        self, tenant_id: str, token: str
    ) -> "InvitationRecord":
        """Look up an invitation by its one-time token.

        The persistence protocol does not support querying config_entries by
        an arbitrary column value (no "select by token" method), so we
        maintain a per-tenant index of invitation ids stored under the
        well-known key ``_invitation_index`` in the ``tenant`` scope.  The
        token match is done in Python after loading each record.
        """
        index_raw = self._db.get_config(
            tenant_id,
            "_invitation_index",
            scope_type="tenant",
            scope_id=tenant_id,
        )
        if not index_raw:
            raise InvitationNotFoundError("no invitations found for tenant")
        for inv_id in index_raw:
            try:
                inv = self._load_invitation_by_id(tenant_id, inv_id)
            except InvitationNotFoundError:
                continue
            if inv.token == token:
                return inv
        raise InvitationNotFoundError(f"token not found: {token[:8]}…")

    def _add_to_index(self, tenant_id: str, invitation_id: str) -> None:
        index = self._db.get_config(
            tenant_id,
            "_invitation_index",
            scope_type="tenant",
            scope_id=tenant_id,
        ) or []
        if invitation_id not in index:
            index.append(invitation_id)
            self._db.set_config(
                tenant_id,
                "_invitation_index",
                index,
                scope_type="tenant",
                scope_id=tenant_id,
            )

    def _save_shared_mailbox(
        self, shared: "SharedMailboxRecord"
    ) -> "SharedMailboxRecord":
        self._db.set_config(
            shared.tenant_id,
            "record",
            shared.model_dump(mode="json"),
            scope_type=self.SHARED_MAILBOX_SCOPE_TYPE,
            scope_id=shared.id,
        )
        # Update index.
        index = self._db.get_config(
            shared.tenant_id,
            "_shared_mailbox_index",
            scope_type="tenant",
            scope_id=shared.tenant_id,
        ) or []
        if shared.id not in index:
            index.append(shared.id)
            self._db.set_config(
                shared.tenant_id,
                "_shared_mailbox_index",
                index,
                scope_type="tenant",
                scope_id=shared.tenant_id,
            )
        return shared

    def _load_shared_mailbox(
        self, tenant_id: str, mailbox_id: str
    ) -> "SharedMailboxRecord":
        from automailic.domain import SharedMailboxRecord as _SMR

        raw = self._db.get_config(
            tenant_id,
            "record",
            scope_type=self.SHARED_MAILBOX_SCOPE_TYPE,
            scope_id=mailbox_id,
        )
        if raw is None:
            from automailic.persistence.base import PersistenceNotFoundError

            raise PersistenceNotFoundError(mailbox_id)
        return _SMR.model_validate(raw)

    # ------------------------------------------------------------------
    # Public API — Invitations
    # ------------------------------------------------------------------

    def invite_user(
        self,
        tenant_id: str,
        email: str,
        *,
        inviter_user_id: str,
        actor_roles: list[str],
        roles: list[str] | None = None,
        ttl_hours: int = DEFAULT_TTL_HOURS,
        invitation_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> "InvitationRecord":
        """Create and persist a pending invitation for ``email``.

        The actor must hold ``org_admin``.  Returns the ``InvitationRecord``
        with a one-time ``token`` that should be embedded in an invitation
        link sent to ``email`` (the transport is out of scope here).
        """
        from automailic.domain import InvitationRecord, InvitationStatus, utc_now

        self._require_org_admin(actor_roles)
        now = utc_now()
        inv = InvitationRecord(
            id=invitation_id or f"inv_{secrets.token_hex(12)}",
            tenant_id=tenant_id,
            email=email,
            inviter_user_id=inviter_user_id,
            roles=roles or [],
            status=InvitationStatus.PENDING,
            token=secrets.token_urlsafe(32),
            created_at=now,
            expires_at=now + timedelta(hours=ttl_hours),
            metadata=metadata or {},
        )
        self._save_invitation(inv)
        self._add_to_index(tenant_id, inv.id)
        return inv

    def revoke_invitation(
        self,
        tenant_id: str,
        invitation_id: str,
        *,
        actor_roles: list[str],
    ) -> "InvitationRecord":
        """Mark a pending invitation as revoked.

        The actor must hold ``org_admin``.  Raises ``InvitationNotFoundError``
        if the invitation does not exist; raises ``InvitationAlreadyUsedError``
        if it is not in ``PENDING`` state.
        """
        from automailic.domain import InvitationStatus, utc_now

        self._require_org_admin(actor_roles)
        inv = self._load_invitation_by_id(tenant_id, invitation_id)
        if inv.status != InvitationStatus.PENDING:
            raise InvitationAlreadyUsedError(
                f"invitation {invitation_id} is already {inv.status}"
            )
        updated = inv.model_copy(
            update={"status": InvitationStatus.REVOKED, "revoked_at": utc_now()}
        )
        return self._save_invitation(updated)

    def accept_invitation(
        self,
        tenant_id: str,
        token: str,
        *,
        user_id: str,
        display_name: str | None = None,
    ) -> "tuple[InvitationRecord, User, Mailbox]":
        """Accept an invitation by token and provision the user + personal mailbox.

        Validates the token, checks expiry, transitions the invitation to
        ``accepted``, upserts the ``User`` record (with the roles carried in
        the invitation), and creates a placeholder personal ``Mailbox``.

        Returns ``(updated_invitation, user, mailbox)``.
        """
        from automailic.domain import (
            InvitationStatus,
            Mailbox,
            User,
            utc_now,
        )

        inv = self._find_invitation_by_token(tenant_id, token)
        if inv.status != InvitationStatus.PENDING:
            raise InvitationAlreadyUsedError(
                f"invitation {inv.id} is already {inv.status}"
            )
        now = utc_now()
        if inv.expires_at is not None and now > inv.expires_at:
            expired = inv.model_copy(update={"status": InvitationStatus.EXPIRED})
            self._save_invitation(expired)
            raise InvitationExpiredError(
                f"invitation {inv.id} expired at {inv.expires_at.isoformat()}"
            )
        # Never let an invitation rewrite an existing account: accepting with the id of a
        # user who already exists (e.g. an admin) would replace their email and roles with
        # the invitation's — an account takeover for anyone holding an invite token.
        try:
            existing = self._db.get_user(tenant_id, user_id)
        except Exception:  # noqa: BLE001 - not found (any backend's not-found error)
            existing = None
        if existing is not None:
            raise ValueError(f"user {user_id!r} already exists; an invitation cannot be accepted onto an existing account")
        # Provision the User record.
        user = User(
            id=user_id,
            tenant_id=tenant_id,
            email=inv.email,
            display_name=display_name,
            roles=list(inv.roles),
            created_at=now,
            updated_at=now,
        )
        self._db.upsert_user(user)
        # Provision a placeholder personal mailbox (no provider config yet —
        # the user will connect via the mailbox-setup flow).
        mailbox_id = f"mbx_{user_id}"
        mailbox = Mailbox(
            id=mailbox_id,
            tenant_id=tenant_id,
            user_id=user_id,
            provider="unconnected",
            address=inv.email,
            created_at=now,
            updated_at=now,
        )
        self._db.upsert_mailbox(mailbox)
        # Mark invitation accepted.
        updated_inv = inv.model_copy(
            update={
                "status": InvitationStatus.ACCEPTED,
                "accepted_at": now,
                "accepted_user_id": user_id,
            }
        )
        self._save_invitation(updated_inv)
        return updated_inv, user, mailbox

    def get_invitation(self, tenant_id: str, invitation_id: str) -> "InvitationRecord":
        """Fetch an invitation by ID."""
        return self._load_invitation_by_id(tenant_id, invitation_id)

    def list_invitations(self, tenant_id: str) -> "list[InvitationRecord]":
        """List all invitations for the tenant (any status)."""
        index = self._db.get_config(
            tenant_id,
            "_invitation_index",
            scope_type="tenant",
            scope_id=tenant_id,
        ) or []
        result = []
        for inv_id in index:
            try:
                result.append(self._load_invitation_by_id(tenant_id, inv_id))
            except InvitationNotFoundError:
                continue
        return result

    # ------------------------------------------------------------------
    # Public API — Shared-address mapping
    # ------------------------------------------------------------------

    def register_shared_mailbox(
        self,
        tenant_id: str,
        *,
        mailbox_id: str,
        address: str,
        display_name: str | None = None,
        viewer_user_ids: list[str] | None = None,
        default_responder_user_id: str | None = None,
        default_author_name: str | None = None,
        is_distribution_list: bool = False,
        actor_roles: list[str],
        metadata: dict[str, Any] | None = None,
    ) -> "SharedMailboxRecord":
        """Register or update a shared mailbox / distribution list record.

        The actor must hold ``org_admin``.  A backing ``Mailbox`` row is
        created with ``user_id = SHARED_MAILBOX_OWNER_ID`` if it does not
        already exist, so that the rest of the persistence layer (conversations,
        messages) can reference it.
        """
        from automailic.domain import (
            Mailbox,
            SharedMailboxRecord,
            SHARED_MAILBOX_OWNER_ID,
            utc_now,
        )
        from automailic.persistence.base import PersistenceNotFoundError

        self._require_org_admin(actor_roles)
        now = utc_now()
        # Ensure the Mailbox record for the shared address exists.
        # If a user with SHARED_MAILBOX_OWNER_ID doesn't exist, upsert one.
        try:
            self._db.get_user(tenant_id, SHARED_MAILBOX_OWNER_ID)
        except PersistenceNotFoundError:
            from automailic.domain import User

            self._db.upsert_user(
                User(
                    id=SHARED_MAILBOX_OWNER_ID,
                    tenant_id=tenant_id,
                    email=f"__shared__@{tenant_id}.internal",
                    display_name="Shared Mailboxes",
                    created_at=now,
                    updated_at=now,
                )
            )
        try:
            self._db.get_mailbox(tenant_id, mailbox_id)
        except PersistenceNotFoundError:
            self._db.upsert_mailbox(
                Mailbox(
                    id=mailbox_id,
                    tenant_id=tenant_id,
                    user_id=SHARED_MAILBOX_OWNER_ID,
                    provider="unconnected",
                    address=address,
                    created_at=now,
                    updated_at=now,
                )
            )
        shared = SharedMailboxRecord(
            id=mailbox_id,
            tenant_id=tenant_id,
            address=address,
            display_name=display_name,
            viewer_user_ids=viewer_user_ids or [],
            default_responder_user_id=default_responder_user_id,
            default_author_name=default_author_name,
            is_distribution_list=is_distribution_list,
            created_at=now,
            updated_at=now,
            metadata=metadata or {},
        )
        return self._save_shared_mailbox(shared)

    def map_user_to_shared_mailbox(
        self,
        tenant_id: str,
        mailbox_id: str,
        user_id: str,
        *,
        actor_roles: list[str],
    ) -> "SharedMailboxRecord":
        """Add ``user_id`` to the viewer list of a shared mailbox.

        Idempotent.  The actor must hold ``org_admin``.
        """
        from automailic.domain import utc_now

        self._require_org_admin(actor_roles)
        shared = self._load_shared_mailbox(tenant_id, mailbox_id)
        if user_id not in shared.viewer_user_ids:
            updated = shared.model_copy(
                update={
                    "viewer_user_ids": [*shared.viewer_user_ids, user_id],
                    "updated_at": utc_now(),
                }
            )
        else:
            updated = shared
        return self._save_shared_mailbox(updated)

    def set_default_responder(
        self,
        tenant_id: str,
        mailbox_id: str,
        *,
        responder_user_id: str | None,
        author_name: str | None = None,
        actor_roles: list[str],
    ) -> "SharedMailboxRecord":
        """Configure the default responder / author for autonomous replies.

        Pass ``responder_user_id=None`` to clear the responder (autonomous
        replies will be gated until one is set).  The actor must hold
        ``org_admin``.
        """
        from automailic.domain import utc_now

        self._require_org_admin(actor_roles)
        shared = self._load_shared_mailbox(tenant_id, mailbox_id)
        updated = shared.model_copy(
            update={
                "default_responder_user_id": responder_user_id,
                "default_author_name": author_name,
                "updated_at": utc_now(),
            }
        )
        return self._save_shared_mailbox(updated)

    def get_shared_mailbox(
        self, tenant_id: str, mailbox_id: str
    ) -> "SharedMailboxRecord":
        """Fetch a shared mailbox record by ID."""
        return self._load_shared_mailbox(tenant_id, mailbox_id)

    def list_shared_mailboxes(self, tenant_id: str) -> "list[SharedMailboxRecord]":
        """List all registered shared mailboxes for the tenant."""
        from automailic.persistence.base import PersistenceNotFoundError

        index = self._db.get_config(
            tenant_id,
            "_shared_mailbox_index",
            scope_type="tenant",
            scope_id=tenant_id,
        ) or []
        result = []
        for mbx_id in index:
            try:
                result.append(self._load_shared_mailbox(tenant_id, mbx_id))
            except PersistenceNotFoundError:
                continue
        return result
