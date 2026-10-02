"""Program backup & restore (Domain 03 T03.E3) — the durability half of the model.

The *program* is the honed automation state: rules + program config (skills, prompt templates,
automation/branding). Two artifacts (``docs/secret-security.md`` §4):

- **Local snapshot** — rate-limited, auto-written to the data dir after every program change,
  encrypted under the **operational root** (via the vault). A same-host safety net against
  corruption / accidental deletion; needs no passphrase.
- **Portable export** — on request, encrypted under a **user recovery passphrase** (Scrypt), so it
  survives loss of the machine and its root. The migration artifact. (Ingested content rides the
  full export — a follow-on; this slice ships the program tier, which is the rate-limited ask.)

Secrets are never in either artifact: only non-secret program prefixes and the rules table are
collected. ``kind=memory`` extraction is deferred until the memory layer has writers.
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from automailic._legacy import LEGACY_NAME
from automailic.domain import ConversationRecord, Mailbox, MessageRecord, RuleRecord, User
from automailic.events import Event
from automailic.persistence.base import AsyncPersistenceDriver
from automailic.security.vault import SecretVault

logger = logging.getLogger(__name__)

MAGIC = "automailic-backup"
_ACCEPTED_MAGIC = frozenset({MAGIC, f"{LEGACY_NAME}-backup"})
ARCHIVE_VERSION = 1
# "program." holds the automation programs (org + per-mailbox source text, fire counts).
PROGRAM_CONFIG_PREFIXES = ("program.", "skill.definition.", "prompt.template.", "automation.", "branding.")

# Portable (passphrase) container: magic line, then salt(16) + nonce(12) + ciphertext.
_PORTABLE_MAGIC = b"ACBAK1\n"
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**15, 8, 1


def _derive_key(passphrase: str, salt: bytes) -> bytes:
    kdf = Scrypt(salt=salt, length=32, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P)
    return kdf.derive(passphrase.encode("utf-8"))


def encrypt_portable(data: bytes, passphrase: str) -> bytes:
    """Self-contained passphrase-encrypted blob (decryptable on a fresh host)."""
    salt = os.urandom(16)
    nonce = os.urandom(12)
    ct = AESGCM(_derive_key(passphrase, salt)).encrypt(nonce, data, _PORTABLE_MAGIC)
    return _PORTABLE_MAGIC + salt + nonce + ct


def decrypt_portable(blob: bytes, passphrase: str) -> bytes:
    if not blob.startswith(_PORTABLE_MAGIC):
        raise ValueError("not an automailic portable backup")
    body = blob[len(_PORTABLE_MAGIC):]
    salt, nonce, ct = body[:16], body[16:28], body[28:]
    return AESGCM(_derive_key(passphrase, salt)).decrypt(nonce, ct, _PORTABLE_MAGIC)


class BackupService:
    def __init__(
        self,
        persistence: AsyncPersistenceDriver,
        vault: SecretVault | None,
        *,
        backup_dir: Path | None,
    ) -> None:
        self._persistence = persistence
        self._vault = vault
        self._backup_dir = backup_dir

    # --- serialization -------------------------------------------------------------------

    async def build_program(self, tenant_id: str) -> dict[str, Any]:
        """Collect the program tier (automation programs + non-secret program config). No
        secrets, by prefix. ``rules`` is kept (empty) for archive-shape compatibility; the
        automation programs travel as ``program.*`` config keys."""
        rules: list[dict[str, Any]] = []
        config: dict[str, Any] = {}
        for prefix in PROGRAM_CONFIG_PREFIXES:
            for key in await self._persistence.list_config_keys(tenant_id, prefix=prefix):
                config[key] = await self._persistence.get_config(tenant_id, key)
        return {
            "magic": MAGIC,
            "version": ARCHIVE_VERSION,
            "kind": "program",
            "tenant_id": tenant_id,
            "rules": rules,
            "config": config,
        }

    @staticmethod
    def serialize(payload: dict[str, Any]) -> bytes:
        return gzip.compress(json.dumps(payload).encode("utf-8"))

    @staticmethod
    def deserialize(raw: bytes) -> dict[str, Any]:
        payload = json.loads(gzip.decompress(raw).decode("utf-8"))
        if payload.get("magic") not in _ACCEPTED_MAGIC:
            raise ValueError("not an automailic backup archive")
        return payload

    async def restore_program(self, tenant_id: str, payload: dict[str, Any]) -> dict[str, int]:
        """Re-import a program payload (idempotent upserts). Returns counts."""
        if payload.get("kind") != "program":
            raise ValueError(f"expected a program archive, got {payload.get('kind')!r}")
        # Legacy archives carry priority-cascade rule rows; restore them so the startup
        # migration can fold them into programs (it never overwrites an existing program).
        for rule in payload.get("rules", []):
            await self._persistence.upsert_rule(RuleRecord.model_validate(rule))
        config = payload.get("config", {})
        for key, value in config.items():
            await self._persistence.set_config(tenant_id, key, value)
        steps = sum(
            text.count("\n## ") + (1 if text.startswith("## ") else 0)
            for key, text in config.items()
            if isinstance(text, str) and key.startswith("program.") and not key.startswith("program.previous.")
        )
        return {"rules": len(payload.get("rules", [])), "steps": steps, "config": len(config)}

    # --- full archive (program + ingested content) ---------------------------------------

    async def build_full(self, tenant_id: str) -> dict[str, Any]:
        """Program + ingested content (users, mailboxes, conversations, messages, events) — the
        self-contained migration artifact. Secrets are still excluded (program tier strips them)."""
        program = await self.build_program(tenant_id)
        users = [u.model_dump(mode="json") for u in await self._persistence.list_users(tenant_id)]
        mailboxes = [m.model_dump(mode="json") for m in await self._persistence.list_mailboxes(tenant_id)]
        conversations: list[dict[str, Any]] = []
        messages: list[dict[str, Any]] = []
        events: list[dict[str, Any]] = []
        for conversation in await self._persistence.list_conversations(tenant_id, limit=None):
            conversations.append(conversation.model_dump(mode="json"))
            for message in await self._persistence.list_messages_by_conversation(tenant_id, conversation.id):
                messages.append(message.model_dump(mode="json"))
            for event in await self._persistence.list_events(tenant_id, conversation.id):
                events.append(event.model_dump(mode="json"))
        return {
            "magic": MAGIC,
            "version": ARCHIVE_VERSION,
            "kind": "full",
            "tenant_id": tenant_id,
            "program": program,
            "users": users,
            "mailboxes": mailboxes,
            "conversations": conversations,
            "messages": messages,
            "events": events,
        }

    async def restore_full(self, tenant_id: str, payload: dict[str, Any]) -> dict[str, int]:
        """Re-import a full archive in FK order: users → mailboxes → program → conversations →
        messages → events. Events are persisted directly (no wake / no side effects on restore)."""
        if payload.get("kind") != "full":
            raise ValueError(f"expected a full archive, got {payload.get('kind')!r}")
        for user in payload.get("users", []):
            await self._persistence.upsert_user(User.model_validate(user))
        for mailbox in payload.get("mailboxes", []):
            await self._persistence.upsert_mailbox(Mailbox.model_validate(mailbox))
        await self.restore_program(tenant_id, payload.get("program", {"kind": "program"}))
        for conversation in payload.get("conversations", []):
            await self._persistence.upsert_conversation(ConversationRecord.model_validate(conversation))
        for message in payload.get("messages", []):
            await self._persistence.upsert_message(MessageRecord.model_validate(message))
        for event in payload.get("events", []):
            model = Event.model_validate(event)
            await self._persistence.append_event(tenant_id, model.conversation_id, model)
        return {
            "users": len(payload.get("users", [])),
            "mailboxes": len(payload.get("mailboxes", [])),
            "conversations": len(payload.get("conversations", [])),
            "messages": len(payload.get("messages", [])),
            "events": len(payload.get("events", [])),
        }

    # --- archive dispatch (kind-aware) ---------------------------------------------------

    async def build_archive(self, tenant_id: str, scope: str) -> dict[str, Any]:
        if scope == "program":
            return await self.build_program(tenant_id)
        if scope == "full":
            return await self.build_full(tenant_id)
        raise ValueError(f"unknown backup scope {scope!r} (expected 'program' or 'full')")

    async def restore_archive(self, tenant_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        kind = payload.get("kind")
        if kind == "program":
            return {"kind": "program", **await self.restore_program(tenant_id, payload)}
        if kind == "full":
            return {"kind": "full", **await self.restore_full(tenant_id, payload)}
        raise ValueError(f"unrecognized archive kind {kind!r}")

    async def export_archive(self, tenant_id: str, passphrase: str, *, scope: str = "full") -> bytes:
        return encrypt_portable(self.serialize(await self.build_archive(tenant_id, scope)), passphrase)

    async def import_archive(self, tenant_id: str, blob: bytes, passphrase: str) -> dict[str, Any]:
        return await self.restore_archive(tenant_id, self.deserialize(decrypt_portable(blob, passphrase)))

    # --- portable export / import (passphrase) -------------------------------------------

    async def export_program(self, tenant_id: str, passphrase: str) -> bytes:
        return encrypt_portable(self.serialize(await self.build_program(tenant_id)), passphrase)

    async def import_program(self, tenant_id: str, blob: bytes, passphrase: str) -> dict[str, int]:
        return await self.restore_program(tenant_id, self.deserialize(decrypt_portable(blob, passphrase)))

    # --- local auto-snapshot (operational root) ------------------------------------------

    def _snapshot_path(self, tenant_id: str) -> Path | None:
        if self._backup_dir is None:
            return None
        safe = base64.urlsafe_b64encode(tenant_id.encode("utf-8")).decode("ascii").rstrip("=")
        return self._backup_dir / safe / "program.acbak"

    async def write_snapshot(self, tenant_id: str) -> Path | None:
        """Write the local, operational-root-encrypted program snapshot. Best-effort."""
        path = self._snapshot_path(tenant_id)
        if path is None or self._vault is None:
            return None
        payload = await self.build_program(tenant_id)
        archive_b64 = base64.b64encode(self.serialize(payload)).decode("ascii")
        envelope = self._vault.encrypt(tenant_id, "backup.program", archive_b64)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".acbak.tmp")
        tmp.write_text(json.dumps(envelope))
        tmp.replace(path)  # atomic
        return path

    async def read_snapshot(self, tenant_id: str) -> dict[str, Any] | None:
        path = self._snapshot_path(tenant_id)
        if path is None or self._vault is None or not path.exists():
            return None
        envelope = json.loads(path.read_text())
        archive_b64 = self._vault.decrypt(tenant_id, "backup.program", envelope)
        return self.deserialize(base64.b64decode(archive_b64))


class RateLimitedSnapshotter:
    """Coalescing trailing debounce: at most one snapshot per ``interval`` per tenant.

    ``request`` is sync (safe to call from a hook); it schedules an async write on the running loop.
    A snapshot reads live state when it fires, so coalesced requests collapse to one fresh write.
    """

    def __init__(
        self,
        write: Callable[[str], Awaitable[Any]],
        *,
        interval: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._write = write
        self._interval = interval
        self._clock = clock
        self._last: dict[str, float] = {}
        self._pending: dict[str, asyncio.Task[Any]] = {}

    def request(self, tenant_id: str) -> None:
        if tenant_id in self._pending:
            return  # already scheduled — coalesced
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no loop (e.g. sync context); snapshot will be taken on the next change
        self._pending[tenant_id] = loop.create_task(self._run(tenant_id))

    async def _run(self, tenant_id: str) -> None:
        try:
            elapsed = self._clock() - self._last.get(tenant_id, float("-inf"))
            wait = self._interval - elapsed
            if wait > 0:
                await asyncio.sleep(wait)
            await self._write(tenant_id)
            self._last[tenant_id] = self._clock()
        except Exception:  # noqa: BLE001 - a backup must never break the change that triggered it
            logger.warning("program snapshot failed for tenant %s", tenant_id, exc_info=True)
        finally:
            self._pending.pop(tenant_id, None)
