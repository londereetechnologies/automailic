"""Per-conversation virtual file system (VFS).

Every conversation/automation gets a path-based file space that unifies two mounts behind
one namespace:

``/mail/<agent_message_id>/body.md``        read-only message body (markdown, unique content)
``/mail/<agent_message_id>/<filename>``     read-only email attachment (lazy driver fetch)
``/workspace/<path>``                        read-write, blob-backed, versioned files

The ``/mail`` mount is a read-only overlay resolved lazily through the email driver and the
agent-message-id machinery (no copying). The ``/workspace`` mount is where *generated* files
live — a quote document produced by an integrated tool, or (in future) virtual-shell output.

This service is deliberately a thin path-based filesystem (``list_dir``/``stat``/``read``/
``write``/``delete``/``resolve_bytes``) so a future virtual shell can wrap the same API and
``ls``/``cat``/write over the identical tree. Both file-delivery surfaces — the download
endpoint and outbound email attach-by-reference — resolve a ``file_ref`` (a VFS path) through
``resolve_bytes``.

Scope boundary: the platform owns file capture, storage, delivery, and audit; document
*generation* remains an integrated/generated tool (see scope-boundary docs).
"""

from __future__ import annotations

import re

import hashlib
from dataclasses import dataclass, field
from typing import Any

from automailic.attachment_tools import AttachmentToolService
from automailic.drivers.manager import AsyncPersistedMailboxDriverManager
from automailic.email import AttachmentDescriptor, EmailNotFoundError
from automailic.events import generate_event_id
from automailic.message_ids import agent_message_id as derive_agent_message_id
from automailic.persistence.base import AsyncPersistenceDriver
from automailic.tool_framework import ToolExecutionContext, ToolValidationError

MOUNT_MAIL = "/mail"
MOUNT_WORKSPACE = "/workspace"
BODY_FILENAME = "body.md"
BODY_MIME = "text/markdown"


class VFSError(ToolValidationError):
    """Base error for VFS operations (maps to a 422 through the tool exception handler)."""


class VFSNotFoundError(VFSError):
    """A path does not resolve to a file or directory."""


class VFSReadOnlyError(VFSError):
    """A mutating operation was attempted on a read-only path (the ``/mail`` mount)."""


@dataclass(slots=True)
class FileNode:
    """A stat entry: a file or directory in the VFS tree."""

    path: str
    kind: str  # "file" | "dir"
    readonly: bool
    source: str  # "mail_body" | "mail_attachment" | "workspace" | "mount"
    filename: str | None = None
    mime_type: str | None = None
    size_bytes: int | None = None
    version: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "kind": self.kind,
            "readonly": self.readonly,
            "source": self.source,
            "filename": self.filename,
            "mime_type": self.mime_type,
            "size_bytes": self.size_bytes,
            "version": self.version,
            **({"metadata": self.metadata} if self.metadata else {}),
        }


@dataclass(slots=True)
class ResolvedFile:
    """The exact bytes behind a file ref plus the identity needed to pin them.

    ``version`` is set for ``/workspace`` files (the mount is versioned); the ``/mail``
    mount is immutable, so its files carry no version and are pinned by ``sha256`` alone.
    """

    path: str
    filename: str
    mime_type: str
    data: bytes
    source: str  # "workspace" | "mail_body" | "mail_attachment"
    version: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def size_bytes(self) -> int:
        return len(self.data)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()

    @property
    def pages(self) -> int | None:
        """Page count when the producer recorded one (e.g. a rendered PDF's provenance)."""
        pages = self.metadata.get("pages")
        return pages if isinstance(pages, int) and not isinstance(pages, bool) and pages > 0 else None


def normalize_path(ref: str) -> str:
    """Normalize a VFS path: absolute, no ``.``/``..`` traversal, no trailing slash.

    Raises ``VFSError`` for empty or escaping paths so neither mount can be left.
    """
    if not isinstance(ref, str) or not ref.strip():
        raise VFSError("path is required")
    raw = ref.strip()
    if not raw.startswith("/"):
        raw = "/" + raw
    parts: list[str] = []
    for segment in raw.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            if not parts:
                raise VFSError(f"path escapes the file system root: {ref!r}")
            parts.pop()
            continue
        parts.append(segment)
    return "/" + "/".join(parts)


class VirtualFileSystem:
    """Conversation-scoped path-based file system. See module docstring."""

    def __init__(
        self,
        persistence: AsyncPersistenceDriver,
        driver_manager: AsyncPersistedMailboxDriverManager,
        *,
        attachment_service: AttachmentToolService | None = None,
    ) -> None:
        self._persistence = persistence
        self._driver_manager = driver_manager
        self._attachments = attachment_service or AttachmentToolService(persistence, driver_manager)

    # ------------------------------------------------------------------
    # Listing / stat
    # ------------------------------------------------------------------

    async def list_dir(self, tenant_id: str, conversation_id: str, path: str = "/") -> list[FileNode]:
        norm = normalize_path(path)
        if norm == "/":
            return [
                FileNode(MOUNT_MAIL, "dir", readonly=True, source="mount"),
                FileNode(MOUNT_WORKSPACE, "dir", readonly=False, source="mount"),
            ]
        if norm == MOUNT_MAIL:
            return await self._list_mail_root(tenant_id, conversation_id)
        if norm.startswith(MOUNT_MAIL + "/"):
            return await self._list_mail_message(tenant_id, conversation_id, norm)
        if norm == MOUNT_WORKSPACE or norm.startswith(MOUNT_WORKSPACE + "/"):
            return await self._list_workspace(tenant_id, conversation_id, norm)
        raise VFSNotFoundError(f"no such directory: {path!r}")

    async def stat(self, tenant_id: str, conversation_id: str, ref: str) -> FileNode:
        norm = normalize_path(ref)
        if norm in ("/", MOUNT_MAIL, MOUNT_WORKSPACE):
            return FileNode(norm, "dir", readonly=(norm != MOUNT_WORKSPACE), source="mount")
        if norm.startswith(MOUNT_WORKSPACE + "/"):
            record = await self._current_workspace_file(tenant_id, conversation_id, norm)
            if record is None:
                raise VFSNotFoundError(f"no such file: {ref!r}")
            return FileNode(
                norm, "file", readonly=False, source="workspace",
                filename=record.filename, mime_type=record.mime_type,
                size_bytes=record.size_bytes, version=record.version,
                metadata={"kind": record.kind, "file_id": record.id, "provenance": record.provenance},
            )
        if norm.startswith(MOUNT_MAIL + "/"):
            return await self._stat_mail(tenant_id, conversation_id, norm)
        raise VFSNotFoundError(f"no such path: {ref!r}")

    # ------------------------------------------------------------------
    # Read / resolve
    # ------------------------------------------------------------------

    async def read(
        self,
        tenant_id: str,
        conversation_id: str,
        ref: str,
        *,
        mode: str = "text",
        pages: str | None = None,
        lines: str | None = None,
    ) -> dict[str, Any]:
        """Read a file's content. Delegates mail-attachment rendering to ``attachment.view``.
        Workspace text longer than one chunk comes back a range of lines at a time."""
        norm = normalize_path(ref)
        if norm.startswith(MOUNT_WORKSPACE + "/"):
            record = await self._current_workspace_file(tenant_id, conversation_id, norm)
            if record is None:
                raise VFSNotFoundError(f"no such file: {ref!r}")
            data = await self._persistence.get_blob(tenant_id, record.blob_ref)
            if mode == "bytes":
                import base64  # noqa: PLC0415

                return {
                    "path": norm, "filename": record.filename, "mime_type": record.mime_type,
                    "encoding": "base64", "content": base64.b64encode(data).decode("ascii"),
                    "size_bytes": record.size_bytes, "version": record.version,
                }
            text = data.decode("utf-8", errors="replace")
            result = {
                "path": norm, "filename": record.filename, "mime_type": record.mime_type,
                "size_bytes": record.size_bytes, "version": record.version,
            }
            return {**result, **_line_chunk(text, lines)}
        if norm.startswith(MOUNT_MAIL + "/"):
            agent_id, leaf = self._split_mail(norm)
            if leaf == BODY_FILENAME:
                record = await self._mail_message_record(tenant_id, conversation_id, agent_id)
                body = record.unique_body or record.snippet or ""
                return {"path": norm, "filename": BODY_FILENAME, "mime_type": BODY_MIME, "content": body}
            # An attachment: delegate to the attachment view tool for image/text/page slicing.
            descriptor = await self._mail_attachment_descriptor(tenant_id, conversation_id, agent_id, leaf)
            context = self._mail_context(tenant_id, conversation_id)
            result = await self._attachments.attachment_view(
                {"agent_message_id": agent_id, "attachment_id": descriptor.id, "mode": mode, "pages": pages},
                context,
            )
            return {"path": norm, **result}
        raise VFSNotFoundError(f"no such file: {ref!r}")

    async def resolve_bytes(
        self, tenant_id: str, conversation_id: str, ref: str, *, version: int | None = None
    ) -> tuple[str, str, bytes]:
        """Return ``(filename, mime_type, raw_bytes)`` for any file ref (see ``resolve_file``)."""
        resolved = await self.resolve_file(tenant_id, conversation_id, ref, version=version)
        return resolved.filename, resolved.mime_type, resolved.data

    async def resolve_file(
        self, tenant_id: str, conversation_id: str, ref: str, *, version: int | None = None
    ) -> ResolvedFile:
        """Resolve any file ref to its exact bytes plus pinning identity.

        Single resolution path shared by the download endpoint and outbound email
        attach-by-reference. Works for both mounts. ``version`` selects an exact
        ``/workspace`` version (superseded versions keep their blob, so an approved
        attachment still resolves after the file is rewritten); a version that no longer
        exists raises ``VFSNotFoundError`` rather than silently resolving to another one.
        The ``/mail`` mount is immutable, so ``version`` is ignored there.
        """
        norm = normalize_path(ref)
        if norm.startswith(MOUNT_WORKSPACE + "/"):
            if version is None:
                record = await self._current_workspace_file(tenant_id, conversation_id, norm)
                if record is None:
                    raise VFSNotFoundError(f"no such file: {ref!r}")
            else:
                record = await self._workspace_file_version(tenant_id, conversation_id, norm, version)
                if record is None:
                    raise VFSNotFoundError(f"version {version} of {ref!r} no longer exists")
            data = await self._persistence.get_blob(tenant_id, record.blob_ref)
            provenance = dict(record.provenance or {})
            metadata: dict[str, Any] = {"file_id": record.id, "kind": record.kind, "state": record.state}
            if "pages" in provenance:
                metadata["pages"] = provenance["pages"]
            return ResolvedFile(
                path=norm, filename=record.filename, mime_type=record.mime_type, data=data,
                source="workspace", version=record.version, metadata=metadata,
            )
        if norm.startswith(MOUNT_MAIL + "/"):
            agent_id, leaf = self._split_mail(norm)
            if leaf == BODY_FILENAME:
                record = await self._mail_message_record(tenant_id, conversation_id, agent_id)
                body = (record.unique_body or record.snippet or "").encode("utf-8")
                return ResolvedFile(
                    path=norm, filename=BODY_FILENAME, mime_type=BODY_MIME, data=body, source="mail_body"
                )
            descriptor, mailbox_id, provider_message_id, driver = await self._mail_attachment_full(
                tenant_id, conversation_id, agent_id, leaf
            )
            data = await driver.get_attachment(mailbox_id, provider_message_id, descriptor.id)
            return ResolvedFile(
                path=norm, filename=descriptor.filename, mime_type=descriptor.mime_type, data=data,
                source="mail_attachment", metadata={"attachment_id": descriptor.id},
            )
        raise VFSNotFoundError(f"cannot resolve bytes for {ref!r}")

    # ------------------------------------------------------------------
    # Write / delete (workspace only)
    # ------------------------------------------------------------------

    async def write(
        self,
        tenant_id: str,
        conversation_id: str,
        path: str,
        data: bytes,
        *,
        mime_type: str = "application/octet-stream",
        filename: str | None = None,
        kind: str = "generated",
        provenance: dict[str, Any] | None = None,
    ):
        """Write a new (or superseding) version of a ``/workspace`` file. Returns ``FileRecord``."""
        norm = normalize_path(path)
        if not norm.startswith(MOUNT_WORKSPACE + "/"):
            raise VFSReadOnlyError(
                f"can only write under {MOUNT_WORKSPACE}/ (the {MOUNT_MAIL} mount is read-only): {path!r}"
            )
        from automailic.domain import FileRecord  # noqa: PLC0415

        prior = await self._current_workspace_file(tenant_id, conversation_id, norm)
        version = (prior.version + 1) if prior is not None else 1
        if prior is not None:
            await self._persistence.update_file(tenant_id, prior.id, {"state": "superseded"})
        blob_ref = await self._persistence.put_blob(tenant_id, data)
        record = FileRecord(
            id=generate_event_id(),
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            path=norm,
            version=version,
            blob_ref=blob_ref,
            filename=filename or norm.rsplit("/", 1)[-1],
            mime_type=mime_type,
            size_bytes=len(data),
            kind=kind,
            state="current",
            provenance=dict(provenance or {}),
        )
        return await self._persistence.create_file(record)

    async def delete(self, tenant_id: str, conversation_id: str, ref: str) -> int:
        """Delete every version of a ``/workspace`` file. Returns versions removed."""
        norm = normalize_path(ref)
        if not norm.startswith(MOUNT_WORKSPACE + "/"):
            raise VFSReadOnlyError(f"cannot delete read-only path {ref!r}")
        files = await self._persistence.list_files_by_conversation(tenant_id, conversation_id)
        removed = 0
        for record in files:
            if record.path == norm:
                await self._persistence.delete_file(tenant_id, record.id)
                removed += 1
        if removed == 0:
            raise VFSNotFoundError(f"no such file: {ref!r}")
        return removed

    # ------------------------------------------------------------------
    # Workspace helpers
    # ------------------------------------------------------------------

    async def _current_workspace_file(self, tenant_id: str, conversation_id: str, norm: str):
        record = await self._persistence.latest_file_by_path(tenant_id, conversation_id, norm)
        if record is None or record.state != "current":
            return None
        return record

    async def _workspace_file_version(
        self, tenant_id: str, conversation_id: str, norm: str, version: int
    ):
        """The exact ``version`` of a workspace path, current or superseded (None if gone)."""
        current = await self._persistence.latest_file_by_path(tenant_id, conversation_id, norm)
        if current is not None and current.version == version:
            return current
        for record in await self._persistence.list_files_by_conversation(tenant_id, conversation_id):
            if record.path == norm and record.version == version:
                return record
        return None

    async def _list_workspace(self, tenant_id: str, conversation_id: str, norm: str) -> list[FileNode]:
        prefix = norm if norm.endswith("/") else norm + "/"
        files = await self._persistence.list_files_by_conversation(tenant_id, conversation_id)
        nodes: list[FileNode] = []
        for record in files:
            if record.state != "current":
                continue
            if not record.path.startswith(prefix) and record.path != norm:
                continue
            nodes.append(
                FileNode(
                    record.path, "file", readonly=False, source="workspace",
                    filename=record.filename, mime_type=record.mime_type,
                    size_bytes=record.size_bytes, version=record.version,
                    metadata={"kind": record.kind, "file_id": record.id},
                )
            )
        return nodes

    # ------------------------------------------------------------------
    # Mail helpers
    # ------------------------------------------------------------------

    def _mail_context(self, tenant_id: str, conversation_id: str) -> ToolExecutionContext:
        return ToolExecutionContext(
            conversation_id=conversation_id,
            run_id="vfs",
            tenant_id=tenant_id,
            tool_name="vfs",
            persistence=self._persistence,
        )

    @staticmethod
    def _split_mail(norm: str) -> tuple[str, str]:
        rest = norm[len(MOUNT_MAIL) + 1 :]
        if "/" not in rest:
            raise VFSNotFoundError(f"{norm!r} is a message directory, not a file")
        agent_id, leaf = rest.split("/", 1)
        if "/" in leaf:
            raise VFSNotFoundError(f"unexpected nested path under a message: {norm!r}")
        return agent_id, leaf

    async def _list_mail_root(self, tenant_id: str, conversation_id: str) -> list[FileNode]:
        records = await self._persistence.list_messages_by_conversation(tenant_id, conversation_id)
        nodes: list[FileNode] = []
        for record in records:
            agent_id = record.agent_message_id or derive_agent_message_id(record.message_id)
            nodes.append(
                FileNode(
                    f"{MOUNT_MAIL}/{agent_id}", "dir", readonly=True, source="mail_attachment",
                    metadata={"subject": record.subject, "from": record.from_address},
                )
            )
        return nodes

    async def _list_mail_message(self, tenant_id: str, conversation_id: str, norm: str) -> list[FileNode]:
        agent_id = norm[len(MOUNT_MAIL) + 1 :]
        record = await self._mail_message_record(tenant_id, conversation_id, agent_id)
        nodes = [
            FileNode(
                f"{MOUNT_MAIL}/{agent_id}/{BODY_FILENAME}", "file", readonly=True,
                source="mail_body", filename=BODY_FILENAME, mime_type=BODY_MIME,
                size_bytes=len((record.unique_body or "").encode("utf-8")),
            )
        ]
        for descriptor in await self._list_attachments(tenant_id, agent_id, conversation_id):
            nodes.append(
                FileNode(
                    f"{MOUNT_MAIL}/{agent_id}/{descriptor.filename}", "file", readonly=True,
                    source="mail_attachment", filename=descriptor.filename,
                    mime_type=descriptor.mime_type, size_bytes=descriptor.size_bytes,
                    metadata={"attachment_id": descriptor.id},
                )
            )
        return nodes

    async def _stat_mail(self, tenant_id: str, conversation_id: str, norm: str) -> FileNode:
        rest = norm[len(MOUNT_MAIL) + 1 :]
        if "/" not in rest:
            await self._mail_message_record(tenant_id, conversation_id, rest)
            return FileNode(norm, "dir", readonly=True, source="mail_attachment")
        agent_id, leaf = self._split_mail(norm)
        if leaf == BODY_FILENAME:
            record = await self._mail_message_record(tenant_id, conversation_id, agent_id)
            return FileNode(
                norm, "file", readonly=True, source="mail_body", filename=BODY_FILENAME,
                mime_type=BODY_MIME, size_bytes=len((record.unique_body or "").encode("utf-8")),
            )
        descriptor = await self._mail_attachment_descriptor(tenant_id, conversation_id, agent_id, leaf)
        return FileNode(
            norm, "file", readonly=True, source="mail_attachment", filename=descriptor.filename,
            mime_type=descriptor.mime_type, size_bytes=descriptor.size_bytes,
            metadata={"attachment_id": descriptor.id},
        )

    async def _mail_message_record(self, tenant_id: str, conversation_id: str, agent_id: str):
        context = self._mail_context(tenant_id, conversation_id)
        record, _, _, _ = await self._attachments._resolve_message({"agent_message_id": agent_id}, context)
        return record

    async def _list_attachments(
        self, tenant_id: str, agent_id: str, conversation_id: str
    ) -> list[AttachmentDescriptor]:
        context = self._mail_context(tenant_id, conversation_id)
        _, mailbox, driver, provider_message_id = await self._attachments._resolve_message(
            {"agent_message_id": agent_id}, context
        )
        return await driver.list_attachments(mailbox.id, provider_message_id)

    async def _mail_attachment_descriptor(
        self, tenant_id: str, conversation_id: str, agent_id: str, filename: str
    ) -> AttachmentDescriptor:
        for descriptor in await self._list_attachments(tenant_id, agent_id, conversation_id):
            if descriptor.filename == filename:
                return descriptor
        raise VFSNotFoundError(f"no attachment named {filename!r} on message {agent_id!r}")

    async def _mail_attachment_full(
        self, tenant_id: str, conversation_id: str, agent_id: str, filename: str
    ):
        context = self._mail_context(tenant_id, conversation_id)
        _, mailbox, driver, provider_message_id = await self._attachments._resolve_message(
            {"agent_message_id": agent_id}, context
        )
        attachments = await driver.list_attachments(mailbox.id, provider_message_id)
        for descriptor in attachments:
            if descriptor.filename == filename:
                return descriptor, mailbox.id, provider_message_id, driver
        raise EmailNotFoundError(f"no attachment named {filename!r} on message {agent_id!r}")


# Workspace text is returned at most this many characters at a time, so a read stays under
# the tool-result cap and is never itself swapped for a preview.
READ_CHUNK_CHARS = 5000


def _line_chunk(text: str, lines: str | None) -> dict[str, Any]:
    """``content`` for a line range of ``text`` (1-based, inclusive), cut to READ_CHUNK_CHARS,
    with ``next_lines`` when more follows. No range and a short file: the whole text."""
    # A line longer than one chunk is split into chunk-sized pieces, each counted as a line,
    # so paging never drops text.
    all_lines = [
        piece
        for line in text.splitlines(keepends=True)
        for piece in (line[i : i + READ_CHUNK_CHARS] for i in range(0, len(line), READ_CHUNK_CHARS))
    ]
    total = len(all_lines)
    if lines is None and len(text) <= READ_CHUNK_CHARS:
        return {"content": text, "total_lines": total}
    start, end = 1, total
    if lines:
        match = re.fullmatch(r"\s*(\d+)\s*(?:-\s*(\d*)\s*)?", str(lines))
        if match is None:
            raise ValueError(f"lines must look like '1-200' or '50', not {lines!r}")
        start = max(1, int(match.group(1)))
        end = int(match.group(2)) if match.group(2) else (start if "-" not in str(lines) else total)
    end = min(max(end, start), total)
    picked: list[str] = []
    size = 0
    last = start - 1
    for number in range(start, end + 1):
        line = all_lines[number - 1]
        if picked and size + len(line) > READ_CHUNK_CHARS:
            break
        picked.append(line)
        size += len(line)
        last = number
    out: dict[str, Any] = {"content": "".join(picked), "lines": f"{start}-{last}", "total_lines": total}
    if last < total:
        out["next_lines"] = f"{last + 1}-{min(total, last + 200)}"
    return out
