# Tooling, Skills & MCP — Architecture & Re-platform Design

**Status:** Design proposal · partly implemented (as of 2026-06-25).

> **Update — MCP is now functional.** The "Why" section below describes the state of the codebase
> *at the time this design was written*; treat it as historical motivation, not current fact. In
> particular, MCP execution is **implemented**: `src/automailic/mcp_runtime.py` maps `McpServerManifest`
> data to `pydantic_ai.mcp.MCPToolset` objects over stdio and HTTP transports (with secret resolution
> and a stdio-command sandbox, `mcp_sandbox.py`), and registered MCP tools execute. See
> `tests/test_mcp_runtime.py`. The strikethrough finding below is retained for design context.

## 1. Why

The current tooling stack reimplements much of pydantic-ai's tool machinery and drifts from the product's actual purpose (let users plug in their own AI capability stack). Concretely, verified in the repo:

- **The model was advertised an empty schema.** `build_pydantic_ai_tools` wrapped a `**kwargs` executor, so pydantic-ai introspected `**kwargs: Any` and sent *no* parameter schema — the model guessed argument names (`driver`, `display_name`), which our strict validator then rejected. (Now patched with `Tool.from_schema`, but it's a symptom of the impedance mismatch.)
- ~~**MCP is non-functional.** `McpServerManifest` is stored with secure-env handling, but there is **no `pydantic_ai.mcp` connection anywhere** — registered MCP "tools" cannot execute.~~ **(Resolved — see the update note at the top: `mcp_runtime.py` now builds and connects `MCPToolset`s and MCP tools execute.)** Since MCP/skill integration *is* the value proposition, closing this gap was the priority.
- **No progressive disclosure.** Every enabled tool's full schema is injected on every turn (a config conversation exposes 20+ built-in schemas at once). Token-heavy and noisy.
- **Schemas are hand-maintained dicts**, not derived from typed models — easy to under-specify (the root cause above).

What's **sound and kept**: the `ToolDefinition` data model, the invocation lifecycle (approval gating, `tool.call_*` events, artifact capture, audit), the rules engine integration (`enable_tools`, `assign_skill`, `assign_model`, `require_approval`), secure-input handling, and the event/conversation model.

## 2. Goals / non-goals

**Goals**
- One central tooling system for **built-in tools, MCP servers, and skills**, all governed identically.
- Leverage pydantic-ai for cross-provider tool calling, schema, and MCP transport — stop reimplementing it.
- **Progressive disclosure**: only the relevant tools/skills are advertised per turn.
- Users add **MCP servers and skills** conversationally (config agent) and via CLI.
- Tool schemas are **typed pydantic models**: strict, self-documenting advertised schema; flexible, repairing validation.

**Non-goals (this phase)**
- Executing arbitrary bundled skill **code** (v1 skills are instructions + tool/MCP references; code-exec is a later capability).
- A web management UI for skills/MCP (chat + CLI now; web later).
- A skill marketplace / sharing.

## 3. Decisions (confirmed)

| # | Decision |
|---|----------|
| D1 | **Skills**: native `SkillDefinition` is canonical, plus a **SKILL.md importer** (Anthropic folder+frontmatter → native model). |
| D2 | **Skill capability**: instructions + declared tool/MCP references only. **No code execution in v1.** |
| D3 | **Activation**: always-present **catalog** (name+description) + an agent **`load_skill`** meta-tool + **rules-engine auto-activation** (`assign_skill`). |
| D4 | **Governance**: **uniform Automailic lifecycle** — built-in, MCP, and skill tools all run through one wrapper that emits events, enforces approval, captures artifacts, audits. pydantic-ai owns schema/transport only. |
| D5 | **MCP transports**: **stdio + streamable-HTTP**. |
| D6 | **Schemas**: **migrate built-in tools to pydantic input models**; generate the advertised JSON schema from them; validate flexibly. |
| D7 | **Config surfaces**: **config-agent tools + CLI** now; web later. |
| D8 | **Always-on core is context-dependent**: the per-surface core differs (config/chat surface vs mail-thread surface); everything else is skill-gated. |

## 4. Target architecture

### 4.1 Layering

```
            ┌─────────────────────────── Agent run (pydantic-ai Agent) ───────────────────────────┐
 model  ◄── │  Toolset advertised this turn = context core + active skills' tools (+ catalog)      │
            └───────────────▲───────────────────────────────────────────────────────────────────┘
                            │ schema + transport (pydantic-ai: Tool.from_schema, pydantic_ai.mcp)
   ┌────────────────────────┴───────────────────────────────────────────────────────────────────┐
   │                         Automailic ToolGateway (uniform lifecycle)                              │
   │   resolve → repair-validate args → approval gate → invoke → events → artifact capture → audit │
   └───┬───────────────────────────┬───────────────────────────────────┬──────────────────────────┘
       │ builtin executor           │ MCP toolset (stdio/http)           │ skill-declared tool refs
       ▼                            ▼                                    ▼
   builtin tool fns           pydantic_ai.mcp.MCPServer*           (no executor of its own;
   (pydantic input models)    (lazily connected, per server)        a skill enables a set of the above)
```

Key inversion vs today: **pydantic-ai produces the toolset** (schemas, MCP transport), and a thin **ToolGateway** wraps every call so our governance is uniform. The gateway is `invoke_tool` evolved — same outcomes/events/approval, but it now also fronts MCP/skill tools.

### 4.2 Tool schemas as pydantic models (D6)

- A tool declares a Pydantic **input model** subclassing a shared base:

  ```python
  class ToolInput(BaseModel):
      # Strict + self-documenting when ADVERTISED; flexible when VALIDATING.
      model_config = ConfigDict(extra="ignore")  # repair: ignore unknowns

  class ConfigureMailboxInput(ToolInput):
      mailbox_id: str = Field(description="The mailbox id to configure.")
      provider: Literal["imap_smtp","microsoft_graph","gmail_api"] | None = Field(
          default=None, description="Driver type; 'imap_smtp' for standard hosts.")
      driver_config: ImapSmtpConfig | GraphConfig | GmailConfig | None = None
      credential_kind: str | None = None
      secret_fields: list[SecretFieldSpec] = Field(default_factory=list)
  ```

- **Advertised schema** = `Model.model_json_schema()` with `additionalProperties: false` and descriptions → the strict, self-documenting contract the LLM sees (via `Tool.from_schema`).
- **Validation** = `Model.model_validate(args)` on a base that **ignores extras** and leans on pydantic's coercion, wrapped by the repairing pass already in `tool_framework` (`_validate_arguments` → coerce types, drop unknowns; missing-required still fails so the model self-corrects). Aliases (e.g. `driver`→`provider`) declared via `Field(validation_alias=AliasChoices(...))`.
- `ToolDefinition.parameters` becomes **generated** from the model rather than hand-written; `ToolDefinition` keeps a reference to its input model (built-ins) or carries the schema verbatim (MCP/custom, where we don't own the model).

### 4.3 Skills (D1, D2, D3)

- **`SkillDefinition`** (evolved): `id, name, description, instructions, activates: list[str]` (tool name globs / mcp-server ids), `triggers` (rule-style match), `enabled`, provenance/metadata. No `steps`-as-code.
- **SKILL.md importer**: parse frontmatter (`name`, `description`, optional `activates`, `triggers`) + body (`instructions`); bundled `refs/` become attachable context, not executed. Produces a `SkillDefinition`.
- **Catalog**: prompt assembly always includes a compact list of available skills (`name — description`) on surfaces where skills apply.
- **`load_skill(name)`** meta-tool: activates a skill for the conversation → injects its `instructions` (a prompt layer, reusing the existing `assign_skill`/`SKILL_ACTIVATED` + `prompt_assembly` overlay path) and enables its declared tools for subsequent turns.
- **Rules auto-activation**: `RuleEffects.assign_skill` (already exists) pre-activates skills by criteria (e.g. `subject ~ invoice`).
- Mechanism: a per-run **`prepare`/dynamic toolset** computes "advertised tools this turn = context core ∪ active skills' tools ∪ catalog/load_skill", so unactivated skills cost only their one-line catalog entry.

### 4.4 MCP (D4, D5)

- Connect via **`pydantic_ai.mcp`** (`MCPServerStdio`, `MCPServerStreamableHTTP`). A registered `McpServerManifest` becomes a live toolset, **lazily connected** when first needed (or when a skill referencing it is active).
- Each MCP tool surfaces as a `ToolDefinition` (`source=MCP_SERVER`, tagged `mcp_server:{id}`) so it flows through the **same gateway** — approval, events, audit, artifact capture all apply.
- **Secrets**: env vars via the existing secure-input flow (`mcp.secret.*`), never in chat. Already modeled in `register_tool_manifest`.
- **Approval default**: MCP tools default to `requires_approval=True` (we can't assess their side effects); rules/config can auto-approve specific servers/tools. *(Resolved as built — annotation-driven, see below.)*

#### As built (2026-09): calls, results → files, approval, import

- **Calls use the raw protocol result.** `mcp_runtime.call_session_tool` goes through the fastmcp client's `call_tool_mcp` and returns the MCP `CallToolResult` (content blocks + `structuredContent` + `isError`); pydantic-ai's `MCPToolset.call_tool`/`direct_call_tool` are not used (4-arg agent API / lossy mapping that drops resource URIs and names). `isError` → `McpToolCallError`, a FAILED outcome the model sees (the session stays warm); transport failures → `ToolFrameworkError` and the server's pooled session is dropped.
- **Warm sessions.** Bootstrap attaches one `McpConnectionPool` (`SetupService.configure_mcp_runtime`): a stdio child / HTTP connection per `(tenant, server, manifest+secret fingerprint)`, idle-evicted after 5 min, closed on manifest change, `mcp.refresh`, unregister and app shutdown (lifespan → `close_mcp_sessions()`); sessions from a finished event loop (CLI/tests) are dropped. Discovery (`refresh`) is always a fresh one-shot connection. Without a pool, calls are one-shot (`keep_alive=False`, the child dies with the call).
- **Result → file contract** (`extract_tool_output` + `ToolingMixin._deliver_mcp_output`). Text/`structuredContent` → `content` (JSON-object/array text is parsed; a lone `{"result": x}` is unwrapped). ImageContent/AudioContent, EmbeddedResource blobs, embedded text resources that aren't `text/plain` (csv, html, json, markdown…) and ResourceLinks (read over the same session with `resources/read`; unreadable links pass through under `links`) become files: `/workspace/<server_id>/<filename>` in the **calling conversation's** VFS, captured as artifacts with provenance (server, tool, arguments, resource URI, run id, PDF `pages`). Filenames are the URL-decoded URI basename / resource name (spaces, parentheses, commas, apostrophes kept; only separators, control chars and leading dots removed; ≤150 chars); an unnamed image next to a named document is `<doc stem>-preview-<n>.png`, anything else unnamed `<tool>-<n>.<ext>`. Writing the same path again creates a new version. With no files the content passes through unwrapped; otherwise the tool returns
  `{"content": …, "files": [{"file_ref", "filename", "mime_type", "size_bytes", "version", "artifact_id", "pages"?, "image"?}], "links"?, "warnings"?}`.
  Preview images (png/jpeg/gif/webp ≤ 3.75 MB, ≤ 4 per result) ride in `files[].image` as data URLs that the gateway swaps for a marker and delivers to the model as vision content (`ToolReturn`), so results and events never carry base64. A file-bearing result too large to stay inline keeps its `files` and saves the full content as `<tool>-output.json|txt`. The agent attaches a file to a reply with `attachments=[{"file_ref": …}]` (optionally pinned by `version`).
- **Annotation-driven approval.** Discovery reads MCP `ToolAnnotations` (`title`, `readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) onto `ToolDefinition.annotations`. `readOnlyHint: true` → `side_effects=False, requires_approval=False`; everything else keeps the gated default. Operator decisions (`apply_approval_default`, change-set `approval_defaults`) are stored as `tool.approval_override.<tool_id>` and re-applied after `refresh` re-registers the tools and on every boot (built-ins are re-registered from code); change-set rollback restores them; unregistering a server clears them. `tools.list` shows `requires_approval` + `annotations`; the generated `mcp.<server_id>` skill labels each tool "read-only, runs without approval" / "needs approval" and explains the `/workspace/<server_id>/` + `file_ref` workflow. **Files are the exception (Sep 2026):** a call that gives an outside tool a conversation file (`{"file_ref"}` in a base64 parameter) always asks — a server's own hints never count — unless an explicit operator policy allows it: a live workflow / program step naming the tool in `auto_approve_tools`, the tool's operator override above, or the server's `mcp.set_file_policy` "send files without asking" (off by default). One rule, `tool_framework.file_send_approval`, used by the gate and the Connections screen; details in `docs/generated-attachments.md` §3b.
- **Manifest + import.** `McpServerManifest` gained `cwd` (stdio, absolute) and `headers` (http/sse; literal / `secret_ref` / `secure_field`, credential headers must be secrets) and the `sse` transport. `SetupService.import_mcp_config` (agent tool `mcp.import_config`, `automailic mcp import <path> [--only a,b] [--overwrite] [--project-dir DIR]`, `POST /api/mcp/import`) takes Claude Code `.mcp.json` / Claude Desktop `claude_desktop_config.json`: server id = slug of the name (`-mcp` suffix if it would shadow a built-in tool family); `${CLAUDE_PROJECT_DIR}`/`${CLAUDE_PLUGIN_ROOT}` → `project_dir` (default: the file's folder, or the parent of `.claude/`); other `${VAR}`/`${VAR:-default}` expand from the Automailic environment except credential-like names; sensitive env/header names and unresolvable header references become secure-input requests (raw secrets are never persisted); expanded paths are normalised. Each server is registered and refreshed; the per-server report lists tools discovered, which run without approval, pending secrets, unresolved variables and errors. `automailic mcp remove <id>` unregisters a server (tools, overrides, generated skill).

### 4.5 Context-dependent always-on core (D8)

The toolset advertised before any skill loads depends on the conversation surface:

| Surface | Always-on core |
|---------|----------------|
| Config/chat (system mailbox) | `load_skill`, skill catalog, `config.get_status`/whoami, and the **setup/config** tool group (mailbox setup, rules, skills, MCP, branding) — this surface *is* the admin console |
| Mail thread (email-keyed) | `load_skill`, skill catalog, core **email read/act** tools (read, reply, forward, move, label); setup/admin gated behind admin-mode + skills |
| Plugin/other | `load_skill`, catalog, minimal read tools |

Everything outside a surface's core is a skill the agent loads or a rule activates. This realizes progressive disclosure without forcing a `load_skill` round-trip for the work each surface exists to do.

### 4.6 Config surfaces (D7)

- **Config-agent tools** (already partly present, recast onto the new model): `skills.add/list/remove/import_skill_md`, `mcp.add/list/remove`, plus the existing tool/rule CRUD — all gated to the privileged config surface.
- **CLI**: `automailic skills …` and `automailic mcp …` for scripting (add/list/remove/import).
- Web management UI: later phase.

## 5. Data model & compatibility

- `ToolDefinition`, events, rules, approval, secure-input — **unchanged on disk**; stored tool/rule configs keep loading. Rules referencing tool names keep working.
- `parameters` is now generated for built-ins (same shape on the wire). New optional fields on `ToolDefinition`/`SkillDefinition` are additive.
- Internal tool **names stay dotted** (`email.reply`); the provider-safe alias + repairing validator already handle the model boundary.

## 6. Security considerations

- **stdio MCP runs user-specified subprocesses** — document the trust model; in local mode the user is trusted, but surface what's being launched and require explicit add via agent/CLI.
- MCP/skill secrets always via secure-input; never logged or placed in chat.
- Approval gating remains the safety net for side-effecting tools (built-in and MCP).
- No arbitrary code execution from skills in v1.

## 7. Phased workstreams (fan-out ready)

- **WS-T0 — Contracts**: `ToolInput` base + schema-generation/validation helpers; evolved `ToolDefinition`/`SkillDefinition`; the ToolGateway interface. (Stable target before fan-out, like the mail-UI WS0.)
- **WS-T1 — Schema migration**: built-in tools declare pydantic input models; `parameters` generated; repairing validation via the base. (Touches `setup_tools`, `email_tools`, etc.)
- **WS-T2 — ToolGateway unification**: route built-in + (future) MCP/skill tools through one lifecycle; pydantic-ai toolset built per-run with `prepare`.
- **WS-T3 — MCP live**: `pydantic_ai.mcp` stdio+HTTP toolsets; manifest→live connection; tools surfaced as governed `ToolDefinition`s; secure env.
- **WS-T4 — Skills core**: evolved `SkillDefinition`, catalog, `load_skill` meta-tool, rules auto-activation, prompt-overlay injection, context-dependent core.
- **WS-T5 — SKILL.md importer** + **CLI** (`skills`, `mcp`) + config-agent tools recast onto the new model.
- **WS-T6 — Built-in re-grouping into skills** per the surface taxonomy (§4.5).

## 8. Open decisions to confirm

1. **MCP approval default** — default all MCP tools to require approval (safe) vs trust-on-add with rule-based gating? (Proposed: require approval by default.) **Resolved (2026-09):** gated by default, except tools the server annotates `readOnlyHint: true`; persisted operator overrides win (§4.4 "As built").
2. **Catalog budget** — cap the always-present skill catalog (e.g. top-N by relevance/recency) once many skills exist? (Proposed: list all until it's a problem, then rank.)
3. **Skill/tool scoping** — are skills tenant-global, or scopable per mailbox/workflow like tools already are? (Proposed: reuse the existing scope-override model.)
4. **Code execution** — confirm it's explicitly out of v1 and tracked as a future capability with its own sandbox design.
