"""A conversation file → another tool's base64 input (tool_framework "file inputs").

A tool parameter that carries file bytes as base64 also accepts ``{"file_ref": …}``: the
registry advertises that to the model, validates the rest of the arguments around it, pins
the ref to ``{file_ref, version, sha256}`` before the approval gate (the reviewer sees
exactly which version leaves), and substitutes base64 of those pinned bytes only into the
arguments handed to the executor. Bytes never reach events or stored arguments.

The last test drives the real demo Drive MCP server (``demo/travel_agency/servers/drive.py``)
over stdio: ``drive.save_file(content_base64={"file_ref": …})`` lands byte-identical in the
drive's state directory.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import Field

from automailic.events import ApprovalGrantedPayload, EventSource, EventType, create_event
from automailic.tool_framework import (
    FILE_INPUT_HINT,
    ApprovalPreview,
    FileInputPath,
    ToolDefinition,
    ToolInvocationStatus,
    ToolSource,
    advertise_file_inputs,
    file_input_paths,
)
from automailic.tool_schema import ToolInput, strict_json_schema

from tests.support_setup_runtime import grant_tool_approval, seed_setup_runtime

QUOTE_REF = "/workspace/design/Quote.pdf"
QUOTE_V1 = b"%PDF-1.4 quote v1 " + bytes(range(256)) * 4
QUOTE_V2 = b"%PDF-1.4 quote v2 -- rewritten after the proposal " + bytes(range(256)) * 4
UPLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "folder": {"type": "string", "description": "Destination folder."},
        "filename": {"type": "string"},
        "content_base64": {"type": "string", "contentEncoding": "base64", "description": "The file bytes"},
    },
    "required": ["folder", "filename", "content_base64"],
}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _run(coro):
    return asyncio.run(coro)


class Recorder:
    """An executor that records the arguments it received (and echoes the bytes back)."""

    def __init__(self, *, echo: bool = False) -> None:
        self.calls: list[dict[str, Any]] = []
        self.echo = echo

    async def __call__(self, args: dict[str, Any], context) -> dict[str, Any]:
        del context
        self.calls.append(json.loads(json.dumps(args)))
        result: dict[str, Any] = {"stored": True}
        if self.echo:
            result["echo"] = args.get("content_base64")
        return result


def _seed(tmp_path):
    runtime, driver, conversation_id = seed_setup_runtime(tmp_path, admin_mode=False)
    return runtime, driver, conversation_id


def _register(runtime, name: str, parameters: dict[str, Any], executor, *, gated: bool, **extra) -> None:
    if not gated:
        # An outside tool that runs without asking even when given a file: files sent to outside
        # tools ask first unless an admin allowed the tool (the durable per-tool override; see
        # tests/test_file_send_policy.py for the rule itself).
        _run(
            runtime.persistence.set_config(
                "tenant_a", f"tool.approval_override.{name.replace('.', '_')}", {"requires_approval": False}
            )
        )
    _run(
        runtime.tool_registry.register_tool(
            ToolDefinition(
                id=name.replace(".", "_"),
                tenant_id="tenant_a",
                name=name,
                description=f"{name} (test)",
                source=extra.pop("source", ToolSource.MCP_SERVER),
                parameters=parameters,
                side_effects=gated,
                requires_approval=gated,
                **extra,
            ),
            executor=executor,
            persist=False,
        )
    )


def _write(runtime, conversation_id: str, path: str, data: bytes, mime: str = "application/pdf"):
    return _run(runtime.vfs.write("tenant_a", conversation_id, path, data, mime_type=mime))


def _invoke(runtime, conversation_id: str, tool: str, arguments: dict[str, Any], **kwargs):
    return _run(runtime.tool_registry.invoke_tool(conversation_id, "run_1", tool, arguments, **kwargs))


def _approve_and_resume(runtime, conversation_id: str, blocked):
    """Mirror AgentRuntime._resume_pending_tool: re-invoke with the STORED (pinned) args."""
    grant_tool_approval(runtime, conversation_id, blocked.approval_request_id)
    return _invoke(
        runtime,
        conversation_id,
        blocked.tool_name,
        dict(blocked.arguments),
        approval_request_id=blocked.approval_request_id,
        call_id=blocked.call_id,
    )


def _events(runtime, conversation_id: str, *types: EventType):
    events = _run(runtime.conversation_manager.get_events("tenant_a", conversation_id))
    return [event for event in events if not types or event.type in types]


def _all_events_json(runtime, conversation_id: str) -> str:
    return json.dumps([event.payload.model_dump(mode="json") for event in _events(runtime, conversation_id)])


# ---------------------------------------------------------------------------
# Detection + the model-facing schema
# ---------------------------------------------------------------------------


def test_detects_file_capable_properties_top_level_and_array_items() -> None:
    schema = {
        "type": "object",
        "properties": {
            "a": {"type": "string", "contentEncoding": "base64"},
            "b": {"type": "string", "format": "byte"},
            "c": {"type": "string", "format": "binary"},
            "photo_base64": {"type": "string"},
            "base64": {"type": "string"},
            "optional": {"anyOf": [{"type": "string"}, {"type": "null"}], "contentEncoding": "base64"},
            "files": {"type": "array", "items": {"$ref": "#/$defs/Item"}},
            # Not file inputs:
            "content": {"type": "string", "description": "Text or base64"},
            "base64ish_count": {"type": "integer"},
            "thumb_base64": {"type": "integer"},
            "tags": {"type": "array", "items": {"type": "string", "contentEncoding": "base64"}},
        },
        "$defs": {"Item": {"type": "object", "properties": {"name": {"type": "string"}, "data_base64": {"type": "string"}}}},
    }
    paths = file_input_paths(schema)
    assert paths == (
        FileInputPath("a"),
        FileInputPath("b"),
        FileInputPath("c"),
        FileInputPath("photo_base64"),
        FileInputPath("base64"),
        FileInputPath("optional"),
        FileInputPath("files", "data_base64"),
    )
    assert FileInputPath("files", "data_base64").label == "files[].data_base64"
    assert file_input_paths({"type": "object", "properties": {"content": {"type": "string"}}}) == ()


def test_advertised_schema_offers_file_ref_and_leaves_the_stored_schema_alone(tmp_path) -> None:
    advertised = advertise_file_inputs(UPLOAD_SCHEMA)
    node = advertised["properties"]["content_base64"]
    assert node["anyOf"][0] == {"type": "string", "contentEncoding": "base64"}
    assert node["anyOf"][1] == {
        "type": "object",
        "properties": {"file_ref": {"type": "string", "description": "A /workspace/… or /mail/<id>/… file in this conversation"}},
        "required": ["file_ref"],
        "additionalProperties": False,
    }
    assert node["description"] == f"The file bytes. {FILE_INPUT_HINT}"
    assert advertised["properties"]["folder"] == UPLOAD_SCHEMA["properties"]["folder"]
    assert "anyOf" not in UPLOAD_SCHEMA["properties"]["content_base64"]  # the original is untouched
    assert advertise_file_inputs(advertised) == advertised  # idempotent

    # Array items (through $defs) and Optional fields are advertised too.
    class Item(ToolInput):
        name: str
        data_base64: str = Field(description="Item bytes")

    class Batch(ToolInput):
        files: list[Item]
        cover: str | None = Field(default=None, json_schema_extra={"contentEncoding": "base64"})

    batch = advertise_file_inputs(strict_json_schema(Batch))
    item_node = batch["$defs"]["Item"]["properties"]["data_base64"]
    assert item_node["anyOf"][-1]["required"] == ["file_ref"] and FILE_INPUT_HINT in item_node["description"]
    cover = batch["properties"]["cover"]
    assert cover["anyOf"][0] == {"type": "string", "contentEncoding": "base64"}
    assert cover["anyOf"][1] == {"type": "null"}

    # The model sees the advertised schema; the registry keeps the tool's own.
    runtime, _, conversation_id = _seed(tmp_path)
    _register(runtime, "drive2.save_file", UPLOAD_SCHEMA, Recorder(), gated=True)
    tools = _run(runtime.tool_registry.build_pydantic_ai_tools("tenant_a", conversation_id, "run_1"))
    tool = next(t for t in tools if t.name == "drive2_save_file")
    assert tool.function_schema.json_schema["properties"]["content_base64"]["anyOf"][1]["properties"].keys() == {"file_ref"}
    stored = runtime.tool_registry.get_tool("tenant_a", "drive2.save_file")
    assert stored.parameters == UPLOAD_SCHEMA
    # Tools without file inputs are advertised exactly as registered.
    plain = next(t for t in tools if t.name == "file_read")
    assert plain.function_schema.json_schema == runtime.tool_registry.get_tool("tenant_a", "file.read").parameters


# ---------------------------------------------------------------------------
# Validation, pinning, substitution
# ---------------------------------------------------------------------------


def test_auto_run_tool_gets_the_pinned_bytes_as_base64_and_events_never_see_them(tmp_path) -> None:
    runtime, _, conversation_id = _seed(tmp_path)
    recorder = Recorder(echo=True)
    _register(runtime, "cms.upload", UPLOAD_SCHEMA, recorder, gated=False)
    _write(runtime, conversation_id, QUOTE_REF, QUOTE_V1)

    outcome = _invoke(
        runtime, conversation_id, "cms.upload",
        {"folder": "Clients/Test", "filename": "q.pdf", "content_base64": {"file_ref": QUOTE_REF}},
    )
    assert outcome.status == ToolInvocationStatus.COMPLETED, outcome.result
    # The executor received base64 of the exact bytes...
    (received,) = recorder.calls
    assert base64.b64decode(received["content_base64"]) == QUOTE_V1
    assert received["folder"] == "Clients/Test"
    # ...while the stored/evented arguments carry only the pin.
    pin = {"file_ref": QUOTE_REF, "version": 1, "sha256": _sha(QUOTE_V1)}
    assert outcome.arguments["content_base64"] == pin
    (started,) = _events(runtime, conversation_id, EventType.TOOL_CALL_STARTED)
    assert started.payload.arguments["content_base64"] == pin
    # An echo of the bytes in the result is scrubbed before it is stored or shown.
    assert outcome.result.data["echo"] == "<file bytes omitted>"
    assert _b64(QUOTE_V1) not in _all_events_json(runtime, conversation_id)
    assert _b64(QUOTE_V1) not in json.dumps(outcome.model_dump(mode="json"))


def test_typed_tool_accepts_the_object_form(tmp_path) -> None:
    class AttachInput(ToolInput):
        title: str
        data_base64: str = Field(description="Raw bytes, base64.")

    runtime, _, conversation_id = _seed(tmp_path)
    recorder = Recorder()
    _run(
        runtime.tool_registry.register_tool(
            ToolDefinition(
                id="test_attach", tenant_id="tenant_a", name="test.attach", description="Attach",
                source=ToolSource.BUILTIN,
            ),
            executor=recorder,
            input_model=AttachInput,
            persist=False,
        )
    )
    _write(runtime, conversation_id, QUOTE_REF, QUOTE_V1)
    outcome = _invoke(runtime, conversation_id, "test.attach", {"title": "Quote", "data_base64": {"file_ref": QUOTE_REF}, "extra": 1})
    assert outcome.status == ToolInvocationStatus.COMPLETED, outcome.result
    (received,) = recorder.calls
    assert received == {"title": "Quote", "data_base64": _b64(QUOTE_V1)}  # repaired (extra dropped) + substituted
    assert outcome.arguments == {"title": "Quote", "data_base64": {"file_ref": QUOTE_REF, "version": 1, "sha256": _sha(QUOTE_V1)}}
    # Plain base64 still works as before.
    _invoke(runtime, conversation_id, "test.attach", {"title": "t", "data_base64": _b64(b"inline")})
    assert recorder.calls[-1]["data_base64"] == _b64(b"inline")
    # A missing required field is still a validation error (the file ref doesn't mask it).
    missing = _invoke(runtime, conversation_id, "test.attach", {"data_base64": {"file_ref": QUOTE_REF}})
    assert missing.status == ToolInvocationStatus.FAILED and missing.result.error_code == "ValidationError"
    assert missing.arguments["data_base64"] == {"file_ref": QUOTE_REF}


def test_array_items_bare_paths_and_malformed_refs(tmp_path) -> None:
    runtime, _, conversation_id = _seed(tmp_path)
    recorder = Recorder()
    schema = {
        "type": "object",
        "properties": {
            "files": {
                "type": "array",
                "items": {"type": "object", "properties": {"name": {"type": "string"}, "data_base64": {"type": "string"}}},
            },
            "cover_base64": {"type": "string"},
        },
    }
    _register(runtime, "cms.batch", schema, recorder, gated=False)
    brochure = b"%PDF-1.4 brochure"
    _write(runtime, conversation_id, QUOTE_REF, QUOTE_V1)
    _write(runtime, conversation_id, "/workspace/drive/Brochure v2.pdf", brochure)

    outcome = _invoke(
        runtime, conversation_id, "cms.batch",
        {
            "files": [
                {"name": "quote", "data_base64": {"file_ref": QUOTE_REF}},
                {"name": "inline", "data_base64": _b64(b"raw")},
            ],
            # A bare VFS path where base64 belongs can't be base64: it is read as a file ref.
            "cover_base64": "/workspace/drive/Brochure v2.pdf",
        },
    )
    assert outcome.status == ToolInvocationStatus.COMPLETED, outcome.result
    (received,) = recorder.calls
    assert [base64.b64decode(item["data_base64"]) for item in received["files"]] == [QUOTE_V1, b"raw"]
    assert base64.b64decode(received["cover_base64"]) == brochure
    assert outcome.arguments["files"][0]["data_base64"]["version"] == 1
    assert outcome.arguments["files"][1]["data_base64"] == _b64(b"raw")
    assert outcome.arguments["cover_base64"] == {
        "file_ref": "/workspace/drive/Brochure v2.pdf", "version": 1, "sha256": _sha(brochure),
    }

    bad = _invoke(runtime, conversation_id, "cms.batch", {"cover_base64": {"path": QUOTE_REF}})
    assert bad.status == ToolInvocationStatus.FAILED and bad.result.error_code == "ValidationError"
    assert "file_ref" in bad.result.message
    assert len(recorder.calls) == 1


def _connect_fake_mailbox(runtime) -> None:
    persistence = runtime.persistence
    _run(persistence.set_config(
        "tenant_a", "email.credentials.mailbox_a", {"kind": "password", "values": {"username": "ops@example.com"}},
    ))
    _run(persistence.set_config(
        "tenant_a", "email.connection.mailbox_a",
        {"provider": "fake", "driver_config": {}, "credential_ref": "email.credentials.mailbox_a"},
    ))
    mailbox = _run(persistence.get_mailbox("tenant_a", "mailbox_a"))
    _run(persistence.upsert_mailbox(mailbox.model_copy(update={"connection_config_ref": "email.connection.mailbox_a"})))


def test_mail_attachment_is_pinned_by_sha256(tmp_path) -> None:
    runtime, driver, conversation_id = _seed(tmp_path)
    _connect_fake_mailbox(runtime)
    recorder = Recorder()
    _register(runtime, "cms.upload", UPLOAD_SCHEMA, recorder, gated=False)
    [message_dir] = _run(runtime.vfs.list_dir("tenant_a", conversation_id, "/mail"))
    ref = f"{message_dir.path}/expenses.csv"
    outcome = _invoke(
        runtime, conversation_id, "cms.upload",
        {"folder": "x", "filename": "e.csv", "content_base64": {"file_ref": ref}},
    )
    assert outcome.status == ToolInvocationStatus.COMPLETED, outcome.result
    csv = driver.attachment_bytes["att-1"]
    assert base64.b64decode(recorder.calls[0]["content_base64"]) == csv
    assert outcome.arguments["content_base64"] == {"file_ref": ref, "sha256": _sha(csv)}  # immutable: no version


# ---------------------------------------------------------------------------
# Approval: preview → pin → approve → exactly the reviewed version
# ---------------------------------------------------------------------------


def test_gated_tool_gets_a_file_preview_and_sends_the_approved_version(tmp_path) -> None:
    runtime, _, conversation_id = _seed(tmp_path)
    recorder = Recorder()
    _register(runtime, "drive2.save_file", UPLOAD_SCHEMA, recorder, gated=True)
    _write(runtime, conversation_id, QUOTE_REF, QUOTE_V1)

    blocked = _invoke(
        runtime, conversation_id, "drive2.save_file",
        {"folder": "Clients/Smith Family", "filename": "Quote.pdf", "content_base64": {"file_ref": QUOTE_REF}},
    )
    assert blocked.status == ToolInvocationStatus.PENDING_APPROVAL
    pin = {"file_ref": QUOTE_REF, "version": 1, "sha256": _sha(QUOTE_V1)}
    assert blocked.arguments["content_base64"] == pin
    assert recorder.calls == []

    (blocked_event,) = _events(runtime, conversation_id, EventType.TOOL_CALL_BLOCKED)
    assert blocked_event.payload.arguments["content_base64"] == pin
    preview = blocked_event.payload.preview
    assert preview["kind"] == "summary"
    # Which file leaves and where to, in plain words (no manifest here: the tool's name).
    assert preview["title"] == "Send Quote.pdf to drive2.save_file"
    assert preview["details"] == [
        {"label": "folder", "value": "Clients/Smith Family"},
        {"label": "filename", "value": "Quote.pdf"},
    ]
    assert preview["summary"] == [f"Sends Quote.pdf (version 1, {len(QUOTE_V1) / 1024:.1f} KB) to drive2.save_file"]
    assert preview["attachments"] == [
        {
            "filename": "Quote.pdf", "mime_type": "application/pdf", "size_bytes": len(QUOTE_V1),
            "sha256": _sha(QUOTE_V1), "file_ref": QUOTE_REF, "version": 1, "source": "file_ref",
        }
    ]
    (requested,) = _events(runtime, conversation_id, EventType.APPROVAL_REQUESTED)
    assert requested.payload.description == "Send Quote.pdf to drive2.save_file"
    assert requested.payload.preview == preview

    # The file is rewritten AFTER the human reviewed v1: the approved call still sends v1.
    _write(runtime, conversation_id, QUOTE_REF, QUOTE_V2)
    resumed = _approve_and_resume(runtime, conversation_id, blocked)
    assert resumed.status == ToolInvocationStatus.COMPLETED, resumed.result
    (received,) = recorder.calls
    assert base64.b64decode(received["content_base64"]) == QUOTE_V1
    events_json = _all_events_json(runtime, conversation_id)
    assert _b64(QUOTE_V1) not in events_json and _b64(QUOTE_V2) not in events_json


def test_sha_mismatch_and_vanished_version_fail_loudly(tmp_path) -> None:
    runtime, _, conversation_id = _seed(tmp_path)
    recorder = Recorder()
    _register(runtime, "drive2.save_file", UPLOAD_SCHEMA, recorder, gated=True)
    _write(runtime, conversation_id, QUOTE_REF, QUOTE_V1)
    args = {"folder": "f", "filename": "q.pdf", "content_base64": {"file_ref": QUOTE_REF}}

    blocked = _invoke(runtime, conversation_id, "drive2.save_file", args)
    tampered = {**blocked.arguments, "content_base64": {**blocked.arguments["content_base64"], "sha256": "0" * 64}}
    grant_tool_approval(runtime, conversation_id, blocked.approval_request_id)
    resumed = _invoke(
        runtime, conversation_id, "drive2.save_file", tampered,
        approval_request_id=blocked.approval_request_id, call_id=blocked.call_id,
    )
    assert resumed.status == ToolInvocationStatus.FAILED
    assert "no longer matches the reviewed file" in resumed.result.message
    failed = _events(runtime, conversation_id, EventType.TOOL_CALL_FAILED)
    assert failed and "no longer matches" in failed[-1].payload.error_message

    blocked = _invoke(runtime, conversation_id, "drive2.save_file", args)
    _run(runtime.vfs.delete("tenant_a", conversation_id, QUOTE_REF))
    resumed = _approve_and_resume(runtime, conversation_id, blocked)
    assert resumed.status == ToolInvocationStatus.FAILED
    assert "no longer exists" in resumed.result.message
    assert recorder.calls == []


def test_missing_file_fails_before_a_human_is_asked(tmp_path) -> None:
    runtime, _, conversation_id = _seed(tmp_path)
    recorder = Recorder()
    _register(runtime, "drive2.save_file", UPLOAD_SCHEMA, recorder, gated=True)
    outcome = _invoke(
        runtime, conversation_id, "drive2.save_file",
        {"folder": "f", "filename": "q.pdf", "content_base64": {"file_ref": "/workspace/nope.pdf"}},
    )
    assert outcome.status == ToolInvocationStatus.FAILED
    assert outcome.result.error_code == "ValidationError"
    assert _events(runtime, conversation_id, EventType.APPROVAL_REQUESTED, EventType.TOOL_CALL_BLOCKED) == []
    assert recorder.calls == []


def test_a_tool_with_its_own_preview_keeps_it_and_sees_the_pin(tmp_path) -> None:
    runtime, _, conversation_id = _seed(tmp_path)
    seen: list[dict[str, Any]] = []

    async def own_preview(args: dict[str, Any], context) -> ApprovalPreview:
        seen.append(args)
        return ApprovalPreview(preview={"kind": "summary", "title": "Publish the brochure", "summary": ["custom"]})

    _register(runtime, "cms.publish", UPLOAD_SCHEMA, Recorder(), gated=True, approval_preview=own_preview)
    _write(runtime, conversation_id, QUOTE_REF, QUOTE_V1)
    blocked = _invoke(
        runtime, conversation_id, "cms.publish",
        {"folder": "f", "filename": "q.pdf", "content_base64": {"file_ref": QUOTE_REF}},
    )
    assert blocked.status == ToolInvocationStatus.PENDING_APPROVAL
    assert seen[0]["content_base64"] == {"file_ref": QUOTE_REF, "version": 1, "sha256": _sha(QUOTE_V1)}
    (event,) = _events(runtime, conversation_id, EventType.TOOL_CALL_BLOCKED)
    assert event.payload.preview == {"kind": "summary", "title": "Publish the brochure", "summary": ["custom"]}


def test_executor_errors_echoing_the_bytes_are_scrubbed(tmp_path) -> None:
    runtime, _, conversation_id = _seed(tmp_path)

    async def explode(args: dict[str, Any], context) -> dict[str, Any]:
        raise RuntimeError(f"server rejected payload {args['content_base64'][:1500]}")

    _register(runtime, "cms.upload", UPLOAD_SCHEMA, explode, gated=False)
    _write(runtime, conversation_id, QUOTE_REF, QUOTE_V1)
    outcome = _invoke(
        runtime, conversation_id, "cms.upload",
        {"folder": "f", "filename": "q.pdf", "content_base64": {"file_ref": QUOTE_REF}},
    )
    assert outcome.status == ToolInvocationStatus.FAILED
    assert "<base64 omitted>" in outcome.result.message
    assert _b64(QUOTE_V1)[:300] not in _all_events_json(runtime, conversation_id)


# ---------------------------------------------------------------------------
# End to end: the real demo Drive MCP server
# ---------------------------------------------------------------------------

DRIVE_SERVER = str(Path(__file__).resolve().parents[1] / "demo" / "travel_agency" / "servers" / "drive.py")


def test_drive_save_file_by_file_ref_end_to_end(tmp_path) -> None:
    pytest.importorskip("mcp")
    pytest.importorskip("fastmcp")
    from automailic.setup.models import ToolRegistrationManifest

    state_dir = tmp_path / "agency-state"
    runtime, _, conversation_id = _seed(tmp_path)
    setup = runtime.setup_service
    manifest = ToolRegistrationManifest.model_validate(
        {
            "type": "mcp_server",
            "server": {
                "id": "drive",
                "name": "Shared Drive",
                "transport": "stdio",
                "command": sys.executable,
                "args": [DRIVE_SERVER],
                "env": {"AGENCY_STATE_DIR": {"value": str(state_dir)}},
            },
        }
    )
    proposal = b"%PDF-1.4 Smith Family proposal " + bytes(range(256)) * 64
    ref = "/workspace/design/Smith Family - Proposal.pdf"
    _write(runtime, conversation_id, ref, proposal)

    async def scenario() -> None:
        try:
            await setup.register_tool_manifest("tenant_a", manifest, actor="test")
            refreshed = await setup.refresh_mcp_server("tenant_a", "drive", actor="test")
            assert refreshed["connected"] is True, refreshed
            await setup.activate_skill("tenant_a", conversation_id, "mcp.drive", actor="test")
            registry = runtime.tool_registry
            stored = registry.get_tool("tenant_a", "drive.save_file")
            assert stored.parameters["properties"]["content_base64"]["contentEncoding"] == "base64"
            tools = await registry.build_pydantic_ai_tools("tenant_a", conversation_id, "run_1")
            advertised = next(t for t in tools if t.name == "drive_save_file").function_schema.json_schema
            assert advertised["properties"]["content_base64"]["anyOf"][1]["required"] == ["file_ref"]

            args = {"folder": "Clients/Test", "filename": "q.pdf", "content_base64": {"file_ref": ref}}
            blocked = await registry.invoke_tool(conversation_id, "run_1", "drive.save_file", args)
            assert blocked.status == ToolInvocationStatus.PENDING_APPROVAL
            events = await runtime.conversation_manager.get_events("tenant_a", conversation_id)
            (blocked_event,) = [e for e in events if e.type == EventType.TOOL_CALL_BLOCKED]
            preview = blocked_event.payload.preview
            assert preview["title"] == "Send Smith Family - Proposal.pdf to Shared Drive (on this computer)"
            assert preview["attachments"][0]["file_ref"] == ref and preview["attachments"][0]["version"] == 1

            await runtime.conversation_manager.append_event(
                "tenant_a",
                conversation_id,
                create_event(
                    conversation_id,
                    EventType.APPROVAL_GRANTED,
                    EventSource(kind="user", identity="user_a"),
                    ApprovalGrantedPayload(request_id=blocked.approval_request_id or "", granted_by="user_a"),
                ),
                dispatch_wake=False,
            )
            done = await registry.invoke_tool(
                conversation_id, "run_1", "drive.save_file", dict(blocked.arguments),
                approval_request_id=blocked.approval_request_id, call_id=blocked.call_id,
            )
            assert done.status == ToolInvocationStatus.COMPLETED, done.result
            assert done.result.data["saved"]["path"] == "/Clients/Test/q.pdf"
            assert done.result.data["saved"]["size_bytes"] == len(proposal)
            events = await runtime.conversation_manager.get_events("tenant_a", conversation_id)
            dumped = json.dumps([e.payload.model_dump(mode="json") for e in events])
            assert _b64(proposal) not in dumped and _b64(proposal)[:200] not in dumped
        finally:
            await setup.close_mcp_sessions()

    asyncio.run(scenario())
    saved = state_dir / "drive" / "files" / "Clients" / "Test" / "q.pdf"
    assert saved.read_bytes() == proposal
