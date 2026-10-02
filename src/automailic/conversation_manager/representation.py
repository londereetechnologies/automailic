"""RepresentationMixin for ConversationManager."""

from __future__ import annotations

import logging

from automailic.domain import ConversationRecord, Mailbox, MailboxView, MessageRecord, ProviderMessageRef, utc_now
from automailic.email import folder_name_of, RawMessage
from automailic.email_rendering import build_email_body_parts, list_inline_image_sources
from automailic.events import EmailReceivedPayload, Event
from automailic.message_ids import agent_message_id
from automailic.net_guard import is_safe_remote_url
from automailic.persistence.base import PersistenceNotFoundError
from automailic.rules import RuleEvaluationResult
from automailic.unique_content import extract_unique_body
from datetime import datetime, timezone
from email.utils import getaddresses, parsedate_to_datetime
from typing import Any
from automailic.conversation_manager.models import AttachmentFetcher, DEFAULT_REMOTE_IMAGE_MAX_BYTES, HTML_TAG_RE

logger = logging.getLogger(__name__)

class RepresentationMixin:
    async def _ensure_mailbox_view(
        self, tenant_id: str, conversation_id: str, mailbox_id: str
    ) -> None:
        """Create a default MailboxView for this mailbox if one does not exist.

        Idempotent: never clobbers an existing view's per-mailbox state.
        """
        existing = await self._persistence.get_mailbox_view(tenant_id, conversation_id, mailbox_id)
        if existing is None:
            await self._persistence.upsert_mailbox_view(
                MailboxView(
                    tenant_id=tenant_id,
                    conversation_id=conversation_id,
                    mailbox_id=mailbox_id,
                )
            )

    async def _attach_fanout_copy(
        self,
        conversation: ConversationRecord,
        mailbox: Mailbox,
        raw_message: RawMessage,
        message_id: str,
    ) -> bool:
        """Attach a fan-out copy of an already-seen message to its mailbox view.

        Returns True if a new view was added (the copy is in a mailbox we hadn't seen
        for this conversation); False for a true duplicate redelivery to a mailbox that
        already holds the message.
        """
        existing_view = await self._persistence.get_mailbox_view(
            mailbox.tenant_id, conversation.id, mailbox.id
        )
        if existing_view is not None:
            return False
        await self._persistence.upsert_mailbox_view(
            MailboxView(
                tenant_id=mailbox.tenant_id,
                conversation_id=conversation.id,
                mailbox_id=mailbox.id,
            )
        )
        await self._merge_provider_ref(mailbox, raw_message, message_id)
        return True

    async def _merge_provider_ref(
        self, mailbox: Mailbox, raw_message: RawMessage, message_id: str
    ) -> None:
        """Record this mailbox copy's provider id on the canonical MessageRecord."""
        try:
            message = await self._persistence.get_message(mailbox.tenant_id, message_id)
        except PersistenceNotFoundError:
            return
        if any(
            ref.mailbox_id == mailbox.id
            and ref.provider_message_id == raw_message.provider_message_id
            for ref in message.provider_refs
        ):
            return
        ref = ProviderMessageRef(
            provider=mailbox.provider,
            provider_message_id=raw_message.provider_message_id,
            message_id=message_id,
            mailbox_id=mailbox.id,
        )
        await self._persistence.upsert_message(
            message.model_copy(update={"provider_refs": [*message.provider_refs, ref]})
        )

    def _message_record(
        self,
        mailbox: Mailbox,
        threading: Any,
        raw_message: RawMessage,
        conversation_id: str,
    ) -> MessageRecord:
        return MessageRecord(
            tenant_id=mailbox.tenant_id,
            message_id=threading.message_id,
            conversation_id=conversation_id,
            mailbox_id=mailbox.id,
            subject=threading.subject,
            from_address=self._first_address(raw_message.raw_headers.get("From", "")),
            to=self._addresses(raw_message.raw_headers.get("To", "")),
            cc=self._addresses(raw_message.raw_headers.get("Cc", "")),
            bcc=self._addresses(raw_message.raw_headers.get("Bcc", "")),
            date=self._message_date(raw_message),
            in_reply_to=threading.in_reply_to,
            references=list(threading.references),
            snippet=self._snippet(raw_message),
            headers=dict(raw_message.raw_headers),
            # `folder` is the folder's name, so replays (program.explain, agent runs) judge
            # `folder:` conditions exactly as the arrival run did.
            metadata={**({"folder": folder_name_of(raw_message)} if folder_name_of(raw_message) else {}), **raw_message.provider_metadata},
            provider_refs=[
                ProviderMessageRef(
                    provider=mailbox.provider,
                    provider_message_id=raw_message.provider_message_id,
                    message_id=threading.message_id,
                    mailbox_id=mailbox.id,
                )
            ],
        )

    async def _enrich_email_representation(
        self,
        message_record: MessageRecord,
        raw_message: RawMessage,
        threading: Any,
        conversation_id: str,
        tenant_id: str,
        rule_evaluation: RuleEvaluationResult | None,
        *,
        attachment_fetcher: AttachmentFetcher | None = None,
    ) -> MessageRecord:
        """Compute and attach the WS-ER-G email-representation fields.

        Sets ``agent_message_id`` (cached short id), ``full_body_ref`` (handle to
        the complete rendered body), and ``unique_body`` (new content only, with
        quoted ancestors we already hold stripped per design §4).

        ``full_body_ref`` decision: it points at the **provider message ref**
        (``"{provider}:{provider_message_id}"``).  ``message.inspect_body``
        already re-fetches the full body from the driver via ``get_message`` and
        re-renders it on demand, so persisting the entire body again would be
        redundant storage.  The ref makes the relationship explicit: given a
        ``MessageRecord`` you can recover the complete body by resolving this ref
        back through the driver — exactly what ``inspect_body`` does today.
        """
        # agent_message_id — cached, still derivable from message_id.
        short_id = agent_message_id(threading.message_id)

        # full_body_ref — point at the provider ref; inspect_body re-fetches.
        provider_ref = None
        if message_record.provider_refs:
            ref = message_record.provider_refs[0]
            provider_ref = f"{ref.provider}:{ref.provider_message_id}"

        # Resolve stored ancestors this message could be quoting.
        ancestor_bodies = await self._ancestor_bodies(
            tenant_id, conversation_id, threading
        )

        signature_policy = "keep"
        if rule_evaluation is not None and rule_evaluation.merged_effects.signature_policy is not None:
            signature_policy = rule_evaluation.merged_effects.signature_policy

        # Layer-0 provider-native hook: a driver that can return just the new
        # part stashes it here (gated by the exclusive_content capability at the
        # driver level).  Absent → fall through to the diff/heuristic layers.
        provider_unique_body = None
        candidate = raw_message.provider_metadata.get("unique_body")
        if isinstance(candidate, str):
            provider_unique_body = candidate

        unique_body = extract_unique_body(
            html_body=raw_message.html_body,
            text_body=raw_message.text_body,
            ancestor_bodies=ancestor_bodies,
            provider_unique_body=provider_unique_body,
            signature_policy=signature_policy,
        )

        # Build the multimodal body (inline images interspersed) for the projected
        # turn — only when we're showing the full body (no quoted history was
        # stripped). For replies that strip ancestors, the projector falls back to
        # the unique_body text path. See §3.3 / §4.3.
        body_content_parts = None
        if not ancestor_bodies:
            body_content_parts = await self._build_body_content_parts(
                raw_message, rule_evaluation, attachment_fetcher
            )

        return message_record.model_copy(
            update={
                "agent_message_id": short_id,
                "full_body_ref": provider_ref,
                "unique_body": unique_body,
                "body_content_parts": body_content_parts,
            }
        )

    async def _build_body_content_parts(
        self,
        raw_message: RawMessage,
        rule_evaluation: RuleEvaluationResult | None,
        attachment_fetcher: AttachmentFetcher | None,
    ) -> list[dict[str, Any]] | None:
        """Resolve inline images and build the interleaved body ContentParts.

        Returns serialized ContentParts when the body has at least one inline
        image we could resolve to bytes; otherwise ``None`` (the projector then
        uses the plain ``unique_body`` text). ``cid:`` images are fetched via the
        driver-bound ``attachment_fetcher``; ``data:`` images carry their own
        bytes; remote ``https`` images are fetched only when the
        ``fetch_remote_images`` rule effect opts in.
        """
        html_body = raw_message.html_body
        if not html_body:
            return None
        sources = list_inline_image_sources(html_body)
        if not sources:
            return None

        effects = rule_evaluation.merged_effects if rule_evaluation is not None else None
        char_budget = (effects.body_char_budget if effects and effects.body_char_budget else 25_000)
        inline_limit = (effects.inline_image_limit if effects and effects.inline_image_limit else 10)
        fetch_remote = bool(effects.fetch_remote_images) if effects else False
        remote_max = (
            effects.remote_image_max_bytes
            if effects and effects.remote_image_max_bytes
            else DEFAULT_REMOTE_IMAGE_MAX_BYTES
        )

        cid_to_attachment = {
            att.content_id: att.id for att in raw_message.attachments if att.content_id
        }

        resolved_bytes: dict[str, bytes] = {}
        for source in sources:
            if source.kind == "cid" and source.content_id and attachment_fetcher is not None:
                attachment_id = cid_to_attachment.get(source.content_id)
                if attachment_id is not None:
                    raw = await self._safe_fetch_attachment(attachment_fetcher, attachment_id)
                    if raw:
                        resolved_bytes[source.src] = raw
            elif source.kind == "remote" and fetch_remote:
                raw = await self._fetch_remote_image(source.src, remote_max)
                if raw:
                    resolved_bytes[source.src] = raw

        parts = build_email_body_parts(
            html_body,
            raw_message.text_body,
            resolved_bytes=resolved_bytes,
            limit=inline_limit,
            char_budget=char_budget,
        )
        # Only persist the multimodal representation if an image actually landed —
        # otherwise the plain-text unique_body path is sufficient and cheaper.
        if not any(part.type == "image" for part in parts):
            return None
        return [part.model_dump() for part in parts]

    @staticmethod
    async def _safe_fetch_attachment(
        attachment_fetcher: AttachmentFetcher, attachment_id: str
    ) -> bytes | None:
        try:
            return await attachment_fetcher(attachment_id)
        except Exception:  # noqa: BLE001 - inline image resolution must not break ingest
            return None

    @staticmethod
    async def _fetch_remote_image(url: str, max_bytes: int) -> bytes | None:
        """Fetch a remote inline image (opt-in). Bounded by *max_bytes* + timeout.

        Returns ``None`` on any failure or when the response is too large/not an
        image. Network egress here signals "email opened" to the sender, so this
        is only reached when the ``fetch_remote_images`` rule effect is on.
        """
        # SSRF guard: never fetch private/loopback/link-local hosts from URLs that
        # arrived in untrusted mail (cloud metadata, internal services, …). Redirects
        # are disabled so a 302 can't escape the check (T06.6).
        if not is_safe_remote_url(url):
            return None
        try:
            import httpx
        except ImportError:  # pragma: no cover - httpx is a runtime dependency
            return None
        try:
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
                response = await client.get(url)
                response.raise_for_status()
                content_type = response.headers.get("content-type", "")
                if content_type and not content_type.lower().startswith("image/"):
                    return None
                data = response.content
                if len(data) > max_bytes:
                    return None
                return data
        except Exception:  # noqa: BLE001
            return None

    async def _ancestor_bodies(
        self,
        tenant_id: str,
        conversation_id: str,
        threading: Any,
    ) -> list[str]:
        """Rendered full bodies of stored ancestors referenced by *threading*.

        An ancestor is any message already in the conversation whose
        ``message_id`` appears in this message's ``in_reply_to``/``references``.
        Only messages we hold count — an uncaptured outbound the user sent from
        their own client is absent here, so its quoted block is kept (design §4.1).
        """
        referenced: set[str] = set()
        if threading.in_reply_to:
            referenced.add(threading.in_reply_to)
        referenced.update(threading.references)
        if not referenced:
            return []
        try:
            messages = await self._persistence.list_messages_by_conversation(tenant_id, conversation_id)
        except PersistenceNotFoundError:
            return []
        bodies: list[str] = []
        for message in messages:
            if message.message_id not in referenced:
                continue
            # Prefer the stored full rendered body when present; otherwise the
            # snippet is a weak fallback (enough for short-tail containment).
            if message.unique_body:
                bodies.append(message.unique_body)
            if message.snippet:
                bodies.append(message.snippet)
        return bodies

    def _message_date(self, raw_message: RawMessage) -> datetime:
        header_value = raw_message.raw_headers.get("Date")
        if header_value:
            try:
                parsed = parsedate_to_datetime(header_value)
                if parsed.tzinfo is None:
                    return parsed.replace(tzinfo=timezone.utc)
                return parsed.astimezone(timezone.utc)
            except (TypeError, ValueError):
                pass
        provider_date = raw_message.provider_metadata.get("date")
        if isinstance(provider_date, str):
            try:
                parsed = datetime.fromisoformat(provider_date)
                if parsed.tzinfo is None:
                    return parsed.replace(tzinfo=timezone.utc)
                return parsed.astimezone(timezone.utc)
            except ValueError:
                pass
        return utc_now()

    def _snippet(self, raw_message: RawMessage) -> str:
        if raw_message.text_body:
            return " ".join(raw_message.text_body.split())[:200]
        if raw_message.html_body:
            return " ".join(HTML_TAG_RE.sub(" ", raw_message.html_body).split())[:200]
        return ""

    def _first_address(self, header_value: str) -> str:
        addresses = self._addresses(header_value)
        return addresses[0] if addresses else ""

    def _first_display_name(self, header_value: str) -> str | None:
        parsed = getaddresses([header_value])
        return parsed[0][0] or None if parsed else None

    def _addresses(self, header_value: str) -> list[str]:
        return [address.lower() for _, address in getaddresses([header_value]) if address]

    def _participants_from_payload(self, payload: EmailReceivedPayload) -> set[str]:
        return {payload.from_address, *payload.to, *payload.cc} - {""}

    def _require_email_payload(self, event: Event) -> EmailReceivedPayload:
        return EmailReceivedPayload.model_validate(event.payload.model_dump(mode="json"))

