"""Contacts / address book (T05.B1).

Resolves names → addresses for the agent and powers UI autocomplete. Two sources,
merged and de-duplicated by email:

1. **Provider contacts** — leans on the mail server where it exposes a contacts /
   people API (Microsoft Graph ``/me/people``). Gated by
   ``DriverCapabilities.contacts``; providers without it contribute nothing here.
2. **Local address book** — derived on the fly from the From/To/Cc of messages
   already in persistence (no separate stored dataset), ranked by how often and
   how recently an address appears. This covers every provider, including the
   IMAP/Gmail case where no live contacts API is wired.

Provider hits outrank local ones; ties break on the local frequency/recency score.
"""

from __future__ import annotations

import inspect
import re
from email.utils import getaddresses, parseaddr
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from automailic.drivers.manager import AsyncPersistedMailboxDriverManager
    from automailic.persistence.base import AsyncPersistenceDriver

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# How many recent messages to mine for the local address book.
_LOCAL_SCAN_LIMIT = 500


class Contact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str
    name: str | None = None
    source: str = "local"  # "provider" | "local"
    score: float = 0.0


def parse_address(raw: str) -> tuple[str | None, str] | None:
    """Parse ``"Name <e@x.com>"`` / ``"e@x.com"`` → ``(name|None, email)``.

    Returns ``None`` when there is no syntactically valid email.
    """
    name, email = parseaddr(raw or "")
    email = email.strip().lower()
    if not email or not _EMAIL_RE.match(email):
        return None
    return (name.strip() or None), email


def _all_addresses(record_from: str, record_to: list[str], record_cc: list[str]) -> list[tuple[str | None, str]]:
    pairs: list[tuple[str | None, str]] = []
    for name, email in getaddresses([record_from, *record_to, *record_cc]):
        cleaned = parse_address(f"{name} <{email}>" if name else email)
        if cleaned is not None:
            pairs.append(cleaned)
    return pairs


class ContactService:
    def __init__(
        self,
        persistence: "AsyncPersistenceDriver",
        driver_manager: "AsyncPersistedMailboxDriverManager",
    ) -> None:
        self._persistence = persistence
        self._driver_manager = driver_manager

    async def search(
        self, tenant_id: str, mailbox_id: str, query: str, *, limit: int = 10
    ) -> list[Contact]:
        query_norm = (query or "").strip().lower()
        provider = await self._provider_contacts(tenant_id, mailbox_id, query_norm, limit=limit)
        local = await self._local_contacts(tenant_id, mailbox_id, query_norm)

        merged: dict[str, Contact] = {}
        # Provider first so it wins de-dup; local fills in names/scores and the rest.
        for contact in [*provider, *local]:
            existing = merged.get(contact.email)
            if existing is None:
                merged[contact.email] = contact
            elif existing.name is None and contact.name:
                existing.name = contact.name

        ranked = sorted(
            merged.values(),
            key=lambda c: (c.source != "provider", -c.score, c.email),
        )
        return ranked[:limit]

    async def resolve(self, tenant_id: str, mailbox_id: str, needle: str) -> Contact | None:
        """Resolve a name or address to a single best-match contact."""
        parsed = parse_address(needle)
        if parsed is not None:
            # Already an address — return it (enriched with a known name if we have one).
            _, email = parsed
            for candidate in await self.search(tenant_id, mailbox_id, email, limit=5):
                if candidate.email == email:
                    return candidate
            return Contact(email=email, name=parsed[0], source="local")
        matches = await self.search(tenant_id, mailbox_id, needle, limit=1)
        return matches[0] if matches else None

    async def _provider_contacts(
        self, tenant_id: str, mailbox_id: str, query: str, *, limit: int
    ) -> list[Contact]:
        try:
            driver = await self._driver_manager.get_driver(tenant_id, mailbox_id)
        except Exception:
            return []
        # get_capabilities is sync on the threaded async wrapper but may be async on
        # a native async driver / test stub — handle both.
        capabilities = driver.get_capabilities()
        if inspect.isawaitable(capabilities):
            capabilities = await capabilities
        if not getattr(capabilities, "contacts", False):
            return []
        try:
            raw = driver.search_contacts(mailbox_id, query, limit=limit)
            if inspect.isawaitable(raw):
                raw = await raw
        except Exception:
            return []
        contacts: list[Contact] = []
        for item in raw:
            email = (item.get("email") or "").strip().lower()
            if email and _EMAIL_RE.match(email):
                contacts.append(Contact(email=email, name=item.get("name"), source="provider", score=1.0))
        return contacts

    async def _local_contacts(self, tenant_id: str, mailbox_id: str, query: str) -> list[Contact]:
        records = await self._persistence.search_messages(
            tenant_id, mailbox_ids=[mailbox_id], limit=_LOCAL_SCAN_LIMIT
        )
        # Frequency + best display name per address.
        counts: dict[str, int] = {}
        names: dict[str, str] = {}
        for record in records:
            for name, email in _all_addresses(record.from_address, record.to, record.cc):
                counts[email] = counts.get(email, 0) + 1
                if name and email not in names:
                    names[email] = name
        contacts: list[Contact] = []
        for email, count in counts.items():
            name = names.get(email)
            if query and query not in email and not (name and query in name.lower()):
                continue
            contacts.append(Contact(email=email, name=name, source="local", score=float(count)))
        return contacts
