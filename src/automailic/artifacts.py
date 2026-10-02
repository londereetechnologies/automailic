"""Versioned artifact capture and in-thread tool re-run (US-QAF-09 / US-QAF-10, R11/R14).

Artifacts produced by integrated tools (e.g. a generated quote document) are captured
as first-class, inspectable, versioned records with provenance. Re-running the producing
tool yields a new version that supersedes — but does not erase — the prior one.

The platform owns capture/versioning/provenance/audit; the document generation itself is
an integrated/generated tool (Scope Boundary).
"""

from __future__ import annotations

from typing import Any

from pydantic import Field

from automailic.domain import ArtifactRecord, utc_now
from automailic.events import (
    EventSource,
    EventType,
    create_event,
    generate_event_id,
)
from automailic.tool_framework import (
    SKILL_GATED_TAG,
    ToolCategory,
    ToolDefinition,
    ToolExecutionContext,
    ToolInvocationStatus,
    ToolRegistry,
    ToolSource,
)
from automailic.tool_schema import ToolInput


class ArtifactManager:
    def __init__(
        self,
        persistence: Any,
        *,
        tool_registry: ToolRegistry | None = None,
        vfs: Any | None = None,
    ) -> None:
        self._persistence = persistence
        self._tool_registry = tool_registry
        # Optional VFS: when provided, binary artifact captures are written as a
        # ``/workspace`` file and the artifact carries a ``file_ref`` to those bytes,
        # so generated documents are downloadable / attachable. Injected by bootstrap.
        self._vfs = vfs

    async def capture(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        lineage: str,
        content: dict[str, Any],
        artifact_type: str = "document",
        provenance: dict[str, Any] | None = None,
        data: bytes | None = None,
        filename: str | None = None,
        mime_type: str | None = None,
        path: str | None = None,
    ) -> ArtifactRecord:
        """Capture content as a new version of ``lineage``, superseding the prior current one.

        When ``data`` (raw bytes) is supplied and a VFS is wired, the bytes are written to
        ``/workspace/<filename>`` (or the explicit ``path``, e.g. ``/workspace/<server>/<name>``,
        with ``filename`` kept as the display/attachment name) as a versioned file and a
        ``file_ref`` (+ ``file_version``) is recorded on the artifact's ``content`` — making
        the document downloadable and attachable to a reply.
        """
        prior = await self.current(tenant_id, conversation_id, lineage)
        version = (prior.version + 1) if prior is not None else 1
        if prior is not None:
            await self._persistence.update_artifact(tenant_id, prior.id, {"state": "superseded"})
        content = dict(content)
        if data is not None:
            if self._vfs is None:
                raise RuntimeError("binary artifact capture requires a VFS")
            resolved_name = filename or f"{lineage}"
            file_record = await self._vfs.write(
                tenant_id,
                conversation_id,
                path or f"/workspace/{resolved_name}",
                data,
                mime_type=mime_type or "application/octet-stream",
                filename=resolved_name,
                kind="generated",
                provenance={"lineage": lineage, **dict(provenance or {})},
            )
            content.update(
                {
                    "file_ref": file_record.path,
                    "filename": file_record.filename,
                    "mime_type": file_record.mime_type,
                    "size_bytes": file_record.size_bytes,
                    "file_version": file_record.version,
                }
            )
        metadata: dict[str, Any] = {
            "lineage": lineage,
            "provenance": dict(provenance or {}),
        }
        if prior is not None:
            metadata["supersedes"] = prior.id
        artifact = ArtifactRecord(
            id=generate_event_id(),
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            type=artifact_type,
            content=content,
            version=version,
            state="current",
            metadata=metadata,
        )
        created = await self._persistence.create_artifact(artifact)
        await self._persistence.append_event(
            tenant_id,
            conversation_id,
            create_event(
                conversation_id,
                EventType.SYSTEM_NOTE,
                EventSource(kind="tool", identity="artifact-manager"),
                {
                    "category": "artifact",
                    "message": f"Captured {artifact_type} '{lineage}' v{version}",
                },
            ),
        )
        return created

    async def list_versions(
        self, tenant_id: str, conversation_id: str, lineage: str
    ) -> list[ArtifactRecord]:
        artifacts = [
            artifact
            for artifact in await self._persistence.list_artifacts_by_conversation(tenant_id, conversation_id)
            if artifact.metadata.get("lineage") == lineage
        ]
        return sorted(artifacts, key=lambda artifact: artifact.version)

    async def current(
        self, tenant_id: str, conversation_id: str, lineage: str
    ) -> ArtifactRecord | None:
        versions = await self.list_versions(tenant_id, conversation_id, lineage)
        return versions[-1] if versions else None

    async def rerun(
        self,
        tenant_id: str,
        conversation_id: str,
        run_id: str,
        *,
        lineage: str,
        tool_name: str,
        arguments: dict[str, Any],
        artifact_type: str = "document",
    ) -> dict[str, Any]:
        """Re-invoke a tool with revised arguments and capture a superseding version (R14)."""
        if self._tool_registry is None:
            raise RuntimeError("ArtifactManager requires a tool registry to re-run tools")
        outcome = await self._tool_registry.invoke_tool(conversation_id, run_id, tool_name, arguments)
        if outcome.status is not ToolInvocationStatus.COMPLETED:
            return {"status": outcome.status, "tool_name": tool_name, "call_id": outcome.call_id}
        result_data = outcome.result.data if outcome.result is not None else None
        artifact = await self.capture(
            tenant_id,
            conversation_id,
            lineage=lineage,
            content={"result": result_data},
            artifact_type=artifact_type,
            provenance={"tool_name": tool_name, "arguments": arguments, "rerun_at": utc_now().isoformat()},
        )
        return {
            "status": outcome.status,
            "artifact_id": artifact.id,
            "version": artifact.version,
            "supersedes": artifact.metadata.get("supersedes"),
        }


class ArtifactCaptureInput(ToolInput):
    lineage: str = Field(description="Artifact lineage identifier.")
    content: dict[str, Any] = Field(description="Content to capture.")
    artifact_type: str | None = Field(default=None, description="Artifact type (default: 'document').")
    provenance: dict[str, Any] | None = Field(default=None, description="Provenance metadata.")


class ArtifactListVersionsInput(ToolInput):
    lineage: str = Field(description="Artifact lineage identifier.")


class ArtifactRerunInput(ToolInput):
    lineage: str = Field(description="Artifact lineage identifier.")
    tool_name: str = Field(description="Tool name to re-run.")
    arguments: dict[str, Any] | None = Field(default=None, description="Revised arguments for the tool.")
    artifact_type: str | None = Field(default=None, description="Artifact type (default: 'document').")


async def register_builtin_artifact_tools(
    tool_registry: ToolRegistry,
    tenant_id: str,
    manager: ArtifactManager,
    *,
    persist: bool = False,
) -> list[ToolDefinition]:
    async def artifact_capture(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        artifact = await manager.capture(
            context.tenant_id,
            context.conversation_id,
            lineage=args["lineage"],
            content=args.get("content", {}),
            artifact_type=args.get("artifact_type", "document"),
            provenance=args.get("provenance"),
        )
        return {"artifact_id": artifact.id, "version": artifact.version, "lineage": args["lineage"]}

    async def artifact_list_versions(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        versions = await manager.list_versions(context.tenant_id, context.conversation_id, args["lineage"])
        return {
            "versions": [
                {"artifact_id": item.id, "version": item.version, "state": item.state}
                for item in versions
            ]
        }

    async def artifact_rerun(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        return await manager.rerun(
            context.tenant_id,
            context.conversation_id,
            context.run_id,
            lineage=args["lineage"],
            tool_name=args["tool_name"],
            arguments=args.get("arguments", {}),
            artifact_type=args.get("artifact_type", "document"),
        )

    definitions_and_executors = [
        (
            ToolDefinition(
                id="builtin_artifact_capture",
                tenant_id=tenant_id,
                name="artifact.capture",
                description="Capture content as a new, versioned artifact (supersedes the prior version of a lineage).",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                tags=[SKILL_GATED_TAG],
            ),
            artifact_capture,
            ArtifactCaptureInput,
        ),
        (
            ToolDefinition(
                id="builtin_artifact_list_versions",
                tenant_id=tenant_id,
                name="artifact.list_versions",
                description="List the versions of an artifact lineage in this conversation.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                tags=[SKILL_GATED_TAG],
            ),
            artifact_list_versions,
            ArtifactListVersionsInput,
        ),
        (
            ToolDefinition(
                id="builtin_artifact_rerun",
                tenant_id=tenant_id,
                name="artifact.rerun",
                description="Re-run a tool with revised arguments and capture a superseding artifact version.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=True,
                tags=[SKILL_GATED_TAG],
            ),
            artifact_rerun,
            ArtifactRerunInput,
        ),
    ]

    registered: list[ToolDefinition] = []
    for definition, executor, input_model in definitions_and_executors:
        registered.append(
            await tool_registry.register_tool(definition, executor=executor, input_model=input_model, persist=persist)
        )
    return registered
