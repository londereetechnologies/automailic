"""Program backup & restore (Domain 03 T03.E3) — the durability half of the model.

The *program* is the honed automation state: rules + program config (skills, prompt templates,
automation/branding). Two artifacts (``docs/secret-security.md`` §4):

- **Local snapshot** — rate-limited, auto-written to the data dir after every program change,
  encrypted under the **operational root** (via the vault). A same-host safety net against
  corruption / accidental deletion; needs no passphrase.
- **Portable export** — on request, encrypted under a **user recovery passphrase** (Scrypt), so it
  survives loss of the machine and its root. The migration artifact. (Ingested content rides the
  full export — a follow-on; this slice ships the program tier, which is the rate-limited ask.)
- **Migration bundle** (``kind=migration``, docs/migration.md) — everything a deployment needs to
  take over from another: the full archive plus every config scope, each mailbox's mail-watch
  cursor (so the new host resumes the feed where the old one stopped, and mail that arrived in
  between is processed as live mail, not skipped), the pending ``later:`` actions, artifacts and
  files, and, unless the caller opts out, the stored secrets. Secrets travel only inside the passphrase-encrypted container,
  are re-encrypted under the target's own root on import, and secrets the source took from the
  environment are never written into it (§3.4: env-owned secrets stay with the deployment).

Secrets are never in the program or full artifacts: only non-secret program prefixes and the
rules table are collected. ``kind=memory`` extraction is deferred until the memory layer has
writers.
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
from automailic.domain import (
    ArtifactRecord,
    ConversationRecord,
    FileRecord,
    Group,
    Mailbox,
    MailboxView,
    Membership,
    MessageRecord,
    RuleRecord,
    User,
    utc_now,
)
from automailic.events import Event
from automailic.ingest.contract import HANDOFF_CONFIG_KEY, WATCH_STATE_KEY, WATCH_STATE_SCOPE
from automailic.persistence.base import AsyncPersistenceDriver, PersistenceNotFoundError
from automailic.security.classification import is_secret_key, secret_env_value
from automailic.security.vault import SecretVault

logger = logging.getLogger(__name__)

MAGIC = "automailic-backup"
_ACCEPTED_MAGIC = frozenset({MAGIC, f"{LEGACY_NAME}-backup"})
ARCHIVE_VERSION = 1
# "program." holds the automation programs (org + per-mailbox source text, fire counts).
PROGRAM_CONFIG_PREFIXES = ("program.", "skill.definition.", "prompt.template.", "automation.", "branding.")

MIGRATION_VERSION = 1
# Config that belongs to one deployment and must not follow the data to another: the vault's
# wrapped key (meaningless under another root); in-flight secure-input, file-drop and MCP
# sign-in requests and one-time secret links (their browser pages died with the old host);
# browser/app sessions and connection-check timestamps of the old host; the handoff marker.
_NON_PORTABLE_CONFIG_PREFIXES = (
    "security.dek.",
    "secure_input.",
    "file_drop.request.",
    "mcp.secret.oauth_state.",
    "mcp.oauth_attempt.",
    "automailic.mcp_oauth.pending",
    "bridge.secret_link.",
    "bridge.secret.reveal.",
    "appsession.",
    "connections.last_check.",
    HANDOFF_CONFIG_KEY,
)
# Config scopes collected per entity, besides the tenant scope.
_MAILBOX_SCOPES = ("mailbox", "shared_mailbox")
_USER_SCOPES = ("user",)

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


def _portable_watch_state(state: dict[str, Any]) -> dict[str, Any]:
    """A mailbox's watch state as the *next* deployment should start it: the feed cursor and
    the last good poll time carry over (resume exactly where the source stopped; if the
    provider has since dropped the cursor, the expired-cursor catch-up lists mail from that
    time). The push subscription does not: it points at the source's public URL, so the
    target makes its own. Errors and failure counts are the source's history, not ours."""
    portable = dict(state)
    portable["subscription"] = None
    portable["enabled"] = True
    portable["last_error"] = None
    portable["consecutive_failures"] = 0
    return portable


def _retenant_full(full: dict[str, Any], tenant_id: str) -> dict[str, Any]:
    """A full archive with every record re-homed to ``tenant_id`` (a cloud deployment rarely
    shares the laptop's tenant id)."""
    def rehome(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{**item, "tenant_id": tenant_id} if "tenant_id" in item else item for item in items]

    program = dict(full.get("program") or {"kind": "program"})
    program["tenant_id"] = tenant_id
    program["rules"] = rehome(program.get("rules", []))
    return {
        **full,
        "tenant_id": tenant_id,
        "program": program,
        **{name: rehome(full.get(name, [])) for name in ("users", "mailboxes", "conversations", "messages", "events")},
    }


async def _exists(getter: Callable[..., Awaitable[Any]], tenant_id: str, record_id: str) -> bool:
    try:
        await getter(tenant_id, record_id)
    except PersistenceNotFoundError:
        return False
    return True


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
        self._delayed_actions: Any = None

    def set_delayed_actions(self, store: Any) -> None:
        """The programs' pending ``later:`` actions (automailic.delayed_actions), which travel
        in a migration bundle. Set at bootstrap."""
        self._delayed_actions = store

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
        # Idempotent: events already here (a re-import) are skipped, and the rest take the next
        # sequence numbers of their conversation instead of asserting the source's.
        known: dict[str, set[str]] = {}
        for event in payload.get("events", []):
            model = Event.model_validate(event)
            if model.conversation_id not in known:
                known[model.conversation_id] = {
                    e.id for e in await self._persistence.list_events(tenant_id, model.conversation_id)
                }
            if model.id in known[model.conversation_id]:
                continue
            await self._persistence.append_event(
                tenant_id, model.conversation_id, model.model_copy(update={"sequence": None})
            )
            known[model.conversation_id].add(model.id)
        return {
            "users": len(payload.get("users", [])),
            "mailboxes": len(payload.get("mailboxes", [])),
            "conversations": len(payload.get("conversations", [])),
            "messages": len(payload.get("messages", [])),
            "events": len(payload.get("events", [])),
        }


    # --- migration bundle (full + every config scope + watch cursors + secrets) ----------

    async def _collect_scope(
        self,
        tenant_id: str,
        scope_type: str,
        scope_id: str | None,
        *,
        include_secrets: bool,
        report: dict[str, list[str]],
    ) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        for key in await self._persistence.list_config_keys(tenant_id, scope_type=scope_type, scope_id=scope_id):
            if key.startswith(_NON_PORTABLE_CONFIG_PREFIXES):
                continue
            if is_secret_key(key):
                if secret_env_value(key) is not None:
                    # Owned by the source deployment's environment: name it so the operator
                    # sets it on the target too, never copy the value into the file.
                    report["secrets_from_env"].append(key)
                    continue
                if not include_secrets:
                    report["secrets_omitted"].append(key)
                    continue
                report["secrets_included"].append(key)
            value = await self._persistence.get_config(tenant_id, key, scope_type=scope_type, scope_id=scope_id)
            if value is None:
                continue
            if key == WATCH_STATE_KEY and scope_type == WATCH_STATE_SCOPE and isinstance(value, dict):
                value = _portable_watch_state(value)
            entries.append({"scope_type": scope_type, "scope_id": scope_id, "key": key, "value": value})
        return entries

    async def build_migration(self, tenant_id: str, *, include_secrets: bool = True) -> dict[str, Any]:
        """Everything another deployment needs to take this tenant's mail over (module doc)."""
        full = await self.build_full(tenant_id)
        report: dict[str, list[str]] = {"secrets_included": [], "secrets_omitted": [], "secrets_from_env": []}
        config = await self._collect_scope(
            tenant_id, "tenant", None, include_secrets=include_secrets, report=report
        )
        for mailbox in full["mailboxes"]:
            for scope_type in _MAILBOX_SCOPES:
                config += await self._collect_scope(
                    tenant_id, scope_type, mailbox["id"], include_secrets=include_secrets, report=report
                )
        for user in full["users"]:
            for scope_type in _USER_SCOPES:
                config += await self._collect_scope(
                    tenant_id, scope_type, user["id"], include_secrets=include_secrets, report=report
                )

        views: list[dict[str, Any]] = []
        for mailbox in full["mailboxes"]:
            views += [v.model_dump(mode="json") for v in await self._persistence.list_mailbox_views_by_mailbox(tenant_id, mailbox["id"])]
        groups = [g.model_dump(mode="json") for g in await self._persistence.list_groups(tenant_id)]
        memberships: list[dict[str, Any]] = []
        for group in groups:
            memberships += [
                m.model_dump(mode="json")
                for m in await self._persistence.list_memberships_by_group(tenant_id, group["id"])
            ]

        artifacts: list[dict[str, Any]] = []
        files: list[dict[str, Any]] = []
        blobs: dict[str, str] = {}
        for conversation in full["conversations"]:
            artifacts += [
                a.model_dump(mode="json")
                for a in await self._persistence.list_artifacts_by_conversation(tenant_id, conversation["id"])
            ]
            for record in await self._persistence.list_files_by_conversation(tenant_id, conversation["id"]):
                files.append(record.model_dump(mode="json"))
                if record.blob_ref and record.blob_ref not in blobs:
                    try:
                        data = await self._persistence.get_blob(tenant_id, record.blob_ref)
                    except PersistenceNotFoundError:
                        continue
                    blobs[record.blob_ref] = base64.b64encode(data).decode("ascii")

        return {
            "magic": MAGIC,
            "version": ARCHIVE_VERSION,
            "kind": "migration",
            "migration_version": MIGRATION_VERSION,
            "tenant_id": tenant_id,
            "exported_at": utc_now().isoformat(),
            "full": full,
            "config": config,
            "mailbox_views": views,
            "groups": groups,
            "memberships": memberships,
            "artifacts": artifacts,
            "files": files,
            "blobs": blobs,
            "delayed_actions": (
                await asyncio.to_thread(self._delayed_actions.export_pending, tenant_id)
                if self._delayed_actions is not None
                else []
            ),
            "report": report,
        }

    async def restore_migration(self, tenant_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Import a migration bundle into ``tenant_id`` (which may differ from the source's:
        every record is re-homed). Idempotent: re-importing the same bundle changes nothing.
        Secret config is written through the encrypting layer, so it lands encrypted under
        this deployment's own root."""
        if payload.get("kind") != "migration":
            raise ValueError(f"expected a migration archive, got {payload.get('kind')!r}")
        if int(payload.get("migration_version", 0)) > MIGRATION_VERSION:
            raise ValueError("this migration bundle was made by a newer automailic; upgrade first")
        full = _retenant_full(payload.get("full", {}), tenant_id)
        counts: dict[str, Any] = dict(await self.restore_full(tenant_id, full))

        for entry in payload.get("config", []):
            scope_type = entry.get("scope_type") or "tenant"
            scope_id = entry.get("scope_id")
            await self._persistence.set_config(
                tenant_id, entry["key"], entry["value"], scope_type=scope_type, scope_id=scope_id
            )
        for view in payload.get("mailbox_views", []):
            await self._persistence.upsert_mailbox_view(MailboxView.model_validate({**view, "tenant_id": tenant_id}))
        for group in payload.get("groups", []):
            await self._persistence.upsert_group(Group.model_validate({**group, "tenant_id": tenant_id}))
        for membership in payload.get("memberships", []):
            await self._persistence.upsert_membership(Membership.model_validate({**membership, "tenant_id": tenant_id}))

        blob_refs: dict[str, str] = {}
        for ref, encoded in payload.get("blobs", {}).items():
            blob_refs[ref] = await self._persistence.put_blob(tenant_id, base64.b64decode(encoded))
        restored_artifacts = restored_files = 0
        for artifact in payload.get("artifacts", []):
            record = ArtifactRecord.model_validate({**artifact, "tenant_id": tenant_id})
            if not await _exists(self._persistence.get_artifact, tenant_id, record.id):
                await self._persistence.create_artifact(record)
                restored_artifacts += 1
        for file in payload.get("files", []):
            record = FileRecord.model_validate(
                {**file, "tenant_id": tenant_id, "blob_ref": blob_refs.get(file.get("blob_ref"), file.get("blob_ref"))}
            )
            if not await _exists(self._persistence.get_file, tenant_id, record.id):
                await self._persistence.create_file(record)
                restored_files += 1

        # Mail mailboxes only: the internal chat/config mailbox has no feed to take over.
        mailbox_ids = [
            m["id"]
            for m in full.get("mailboxes", [])
            if m.get("provider") != "system" and not (m.get("settings") or {}).get("system_mailbox")
        ]
        if self._delayed_actions is not None and "delayed_actions" in payload:
            # A marker here means this deployment is taking back mail it handed off before.
            coming_back = await self._persistence.get_config(tenant_id, HANDOFF_CONFIG_KEY) is not None
            counts["delayed_actions"] = await asyncio.to_thread(
                self._delayed_actions.import_pending,
                tenant_id,
                payload["delayed_actions"],
                supersede_mailboxes=mailbox_ids if coming_back else None,
            )

        report = payload.get("report", {})
        counts.update(
            {
                "config": len(payload.get("config", [])),
                "mailbox_views": len(payload.get("mailbox_views", [])),
                "groups": len(payload.get("groups", [])),
                "artifacts": restored_artifacts,
                "files": restored_files,
                "secrets": len(report.get("secrets_included", [])),
                "secrets_to_provide": sorted(
                    set(report.get("secrets_omitted", [])) | set(report.get("secrets_from_env", []))
                ),
                "mailbox_ids": mailbox_ids,
            }
        )
        return counts

    async def export_migration(
        self, tenant_id: str, passphrase: str, *, include_secrets: bool = True
    ) -> tuple[bytes, dict[str, list[str]]]:
        """The encrypted migration bundle, plus what it says about secrets (for the operator)."""
        payload = await self.build_migration(tenant_id, include_secrets=include_secrets)
        return encrypt_portable(self.serialize(payload), passphrase), payload["report"]

    # --- archive dispatch (kind-aware) ---------------------------------------------------

    async def build_archive(self, tenant_id: str, scope: str) -> dict[str, Any]:
        if scope == "program":
            return await self.build_program(tenant_id)
        if scope == "full":
            return await self.build_full(tenant_id)
        if scope == "migration":
            return await self.build_migration(tenant_id)
        raise ValueError(f"unknown backup scope {scope!r} (expected 'program', 'full' or 'migration')")

    async def restore_archive(self, tenant_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        kind = payload.get("kind")
        if kind == "program":
            return {"kind": "program", **await self.restore_program(tenant_id, payload)}
        if kind == "full":
            return {"kind": "full", **await self.restore_full(tenant_id, payload)}
        if kind == "migration":
            return {"kind": "migration", **await self.restore_migration(tenant_id, payload)}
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
