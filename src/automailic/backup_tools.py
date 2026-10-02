"""Agentic backup import via the file-drop pattern (Domain 03 T03.E5).

Mirrors secure-input: ``backup.import`` opens a **file-drop request** (a record + a
``FILE_DROP_REQUESTED`` event so a drop widget renders in the timeline) and returns "awaiting
upload"; the agent's turn ends. When the user drops a file, the upload endpoint calls
``BackupCoordinator.fulfil_import`` which runs the restore and appends a ``FILE_DROP_FULFILLED``
event with ``dispatch_wake=True`` — the agent resumes and sees the result.

The flow: *user asks to import → agent calls ``backup.import`` → drop widget appears → user drops the
backup file → import runs → agent is woken with the result → conversation continues.*
"""

from __future__ import annotations

import base64
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from automailic.conversation_manager import ConversationManager
from automailic.events import (
    EventSource,
    EventType,
    FileDropFulfilledPayload,
    FileDropRequestedPayload,
    create_event,
    generate_event_id,
)
from automailic.persistence.base import AsyncPersistenceDriver
from automailic.security.backup import BackupService
from automailic.domain import utc_now
from automailic.tool_framework import (
    ADMIN_TOOL_TAG,
    ToolCategory,
    ToolDefinition,
    ToolExecutionContext,
    ToolRegistry,
    ToolSource,
)

FILE_DROP_PURPOSE_BACKUP_IMPORT = "backup_import"
_REQUEST_KEY_PREFIX = "file_drop.request."


class FileDropRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    tenant_id: str
    conversation_id: str
    purpose: str = FILE_DROP_PURPOSE_BACKUP_IMPORT
    prompt: str = "Drop a backup file to import."
    accept: str | None = ".acbak"
    status: str = "awaiting"  # awaiting | fulfilled | failed
    filename: str | None = None
    created_at: Any = Field(default_factory=lambda: utc_now().isoformat())


def _request_key(request_id: str) -> str:
    return f"{_REQUEST_KEY_PREFIX}{request_id}"


class BackupCoordinator:
    """Opens file-drop requests for imports and fulfils them when a file arrives."""

    def __init__(
        self,
        persistence: AsyncPersistenceDriver,
        conversation_manager: ConversationManager,
        backup_service: BackupService,
    ) -> None:
        self._persistence = persistence
        self._conversation_manager = conversation_manager
        self._backup_service = backup_service

    async def open_import_request(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        prompt: str | None = None,
        actor: str = "agent",
    ) -> FileDropRequest:
        request = FileDropRequest(
            id=generate_event_id(),
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            prompt=prompt or "Drop a backup file (.acbak) to import.",
        )
        await self._persistence.set_config(tenant_id, _request_key(request.id), request.model_dump(mode="json"))
        await self._conversation_manager.append_event(
            tenant_id,
            conversation_id,
            create_event(
                conversation_id,
                EventType.FILE_DROP_REQUESTED,
                EventSource(kind="agent", identity=actor),
                FileDropRequestedPayload(
                    request_id=request.id,
                    purpose=request.purpose,
                    prompt=request.prompt,
                    accept=request.accept,
                ),
            ),
            dispatch_wake=False,
        )
        return request

    async def get_request(self, tenant_id: str, request_id: str) -> FileDropRequest | None:
        raw = await self._persistence.get_config(tenant_id, _request_key(request_id))
        return None if raw is None else FileDropRequest.model_validate(raw)

    async def list_pending(self, tenant_id: str) -> list[FileDropRequest]:
        requests: list[FileDropRequest] = []
        for key in await self._persistence.list_config_keys(tenant_id, prefix=_REQUEST_KEY_PREFIX):
            raw = await self._persistence.get_config(tenant_id, key)
            if raw is not None:
                record = FileDropRequest.model_validate(raw)
                if record.status == "awaiting":
                    requests.append(record)
        return requests

    async def fulfil_import(
        self,
        tenant_id: str,
        request_id: str,
        *,
        data: bytes,
        passphrase: str,
        filename: str | None = None,
        actor: str = "user",
    ) -> dict[str, Any]:
        request = await self.get_request(tenant_id, request_id)
        if request is None:
            raise ValueError(f"file-drop request {request_id!r} not found")
        if request.status != "awaiting":
            raise ValueError(f"file-drop request {request_id!r} already {request.status}")

        ok = True
        try:
            result = await self._backup_service.import_archive(tenant_id, data, passphrase)
            summary = _summarize_import(result)
        except Exception as exc:  # noqa: BLE001 - surface a failed import to the agent, don't crash
            ok = False
            result = {"error": str(exc)}
            summary = f"Import failed: {exc}"

        updated = request.model_copy(update={"status": "fulfilled" if ok else "failed", "filename": filename})
        await self._persistence.set_config(tenant_id, _request_key(request.id), updated.model_dump(mode="json"))
        await self._conversation_manager.append_event(
            tenant_id,
            request.conversation_id,
            create_event(
                request.conversation_id,
                EventType.FILE_DROP_FULFILLED,
                EventSource(kind="user", identity=actor),
                FileDropFulfilledPayload(
                    request_id=request.id,
                    purpose=request.purpose,
                    filename=filename,
                    ok=ok,
                    summary=summary,
                ),
            ),
            dispatch_wake=True,  # resume the agent so it reacts to the import result
        )
        return {"ok": ok, "request_id": request.id, "summary": summary, "result": result}


def _summarize_import(result: dict[str, Any]) -> str:
    kind = result.get("kind", "archive")
    counts = ", ".join(f"{v} {k}" for k, v in result.items() if k != "kind" and isinstance(v, int))
    return f"Imported {kind} backup ({counts})." if counts else f"Imported {kind} backup."


async def register_backup_tools(
    tool_registry: ToolRegistry,
    tenant_id: str,
    coordinator: BackupCoordinator,
    *,
    persist: bool = False,
) -> list[ToolDefinition]:
    async def backup_import(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        prompt = args.get("prompt") if isinstance(args, dict) else None
        request = await coordinator.open_import_request(
            context.tenant_id, context.conversation_id, prompt=prompt
        )
        return {
            "status": "awaiting_upload",
            "request_id": request.id,
            "instructions": (
                "A file-drop widget is now shown in the conversation. Tell the user to drop or "
                "browse for their backup file; the import runs automatically and you will be "
                "resumed with the result. Do not call this again while one is pending."
            ),
        }

    definition = ToolDefinition(
        id="builtin_backup_import",
        tenant_id=tenant_id,
        name="backup.import",
        tags=[ADMIN_TOOL_TAG],
        description=(
            "Begin importing a backup the user has, by showing a file-drop widget in the "
            "conversation. Call this when the user wants to restore or migrate from a backup "
            "file. It returns immediately with status 'awaiting_upload'; the user then drops or "
            "browses for the file, the import runs, and you are woken with the result. Optional "
            "'prompt' customizes the widget's instruction text."
        ),
        source=ToolSource.BUILTIN,
        category=ToolCategory.AUTOMATION,
        side_effects=False,  # opens a widget; the actual restore happens on upload
        parameters={
            "type": "object",
            "properties": {"prompt": {"type": "string", "description": "Instruction shown in the drop widget."}},
            "additionalProperties": False,
        },
    )
    registered = await tool_registry.register_tool(definition, executor=backup_import, persist=persist)
    return [registered]
