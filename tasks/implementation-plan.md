# Implementation Plan — Quote Automation + Skill Authoring / Approval Gating

Consolidates the three story files into a code-grounded requirements list and an ordered update plan.

- Stories: `tasks/user-stories/quote-automation-end-to-end.md` (US-QAE-*), `tasks/user-stories/quote-automation-functional-requirements.md` (US-QAF-*), `tasks/user-stories/skill-authoring-and-approval-gating.md` (US-SDA-*), `tasks/user-stories/entity-resolution-on-inbound.md` (US-ER-*).
- **Scope boundary:** Automailic builds email + chat automation; domain tools (CRM, sourcing, doc generation) are integrated or generated, never built. See the Scope Boundary in the QAF file.

## What already exists (grounding — do not rebuild)

Verified in `src/automailic`:

- **Rules engine** (`rules.py`): full match/merge/priority; effects include `enable_tools`, `disable_tools`, `require_approval`, `auto_approve_tools`, `tool_argument_defaults`, `tool_context_overlays`, `inject_context`, `prompt_overlay`, `assign_prompt`, `assign_skill`, `force_tool`, `set_label`, `initialization_policy`. **No routing/folder/redirect effect.**
- **Tool framework** (`tool_framework.py`): registry, scope resolution, invocation lifecycle, approval flow (`TOOL_CALL_BLOCKED` + `APPROVAL_REQUESTED`), `ToolDefinition.requires_approval` + `default_requires_approval` (falls back to `side_effects`), `ToolApprovalResolver` hook, rule-driven approval override.
- **Config-agent surface** (`setup_tools.py` `SetupService`): `skills_register/list/activate`, `tools_register/unregister/list/enable/disable`, `rules_create/update/delete/list/test`, MCP manifests, secure input. `SkillDefinition` model exists. **No risk analysis, no doc ingestion, no skill synthesis, no change-set/bundle, no practice loop.**
- **Skills**: `SkillDefinition` + `register_skill` + `activate_skill` + `SKILL_ACTIVATED` event + `ConversationRecord.active_skills`.
- **Prompt assembly** (`prompt_assembly.py`): consumes `prompt_overlay`, `inject_context`, `assign_prompt`.
- **Artifacts**: `ArtifactRecord` has `version`, `type`, `content`, `state`.
- **Email actions / events**: `EMAIL_MOVED`, `EMAIL_LABELED`, etc. event types exist.

## Requirements List

Status: **Exists** (done) · **Partial** (mechanism present, capability missing) · **New**.

### Design-time loop (teach → practice → commit)

| ID | Requirement | Status | Stories | Target |
|----|-------------|--------|---------|--------|
| R1 | Load an example conversation into the config context (teach-by-example) | New | QAF-01 | setup_tools, conversation_manager |
| R2 | Capture operator process as a structured, versioned requirements artifact | New | QAF-02 | setup_tools, domain (ArtifactRecord) |
| R3 | Ingest a document into a config session + extract content | New | SDA-F01 | setup_tools, attachment_tools |
| R4 | Synthesize a skill (prompt + activation rule) from a source | Partial | SDA-F02, QAF | setup_tools (SkillDefinition exists) |
| R5 | Propose a coordinated change-set across rules+prompts+tools+skills | New | QAF-03 | setup_tools |
| R6 | Practice/simulate a draft config against an example, iterating, side-effect-free | Partial | QAF-04 | new sim harness over rules+agent_runtime (test_rule exists) |
| R7 | Commit an automation bundle atomically + joint rollback | New | QAF-05 | setup_tools, persistence |

### Execution loop

| ID | Requirement | Status | Stories | Target |
|----|-------------|--------|---------|--------|
| R8 | Routing policy as a rule effect (folder / label / tag / redirect-DL / classify-only) | Partial | QAF-06 | rules.py (+ conversation_manager / email_tools) |
| R9 | Pre-start enrichment hook: forced resolver tool's result captured into conversation state + exposed to the agent context **and** downstream tool execution context ("who are we talking to") | New | QAF-07, **US-ER-F03** | agent_runtime, tool_framework |
| R9b | Force resolution on **new-conversation** inbound mail + resolve-then-search skill fallback | Covered (compose) | US-ER-F02 | `force_tool` + `thread_length` + `assign_skill` (R4/R5/R7) |
| R9c | Register a bring-your-own resolver/search callable as a custom tool receiving the inbound email object | Extend | US-ER-F01 | tool_framework, setup_tools (overlaps R17) |
| R10 | Bind external sourcing tools to a workflow w/ contextual defaults | Exists | QAF-08 | tool reg + `tool_argument_defaults` |
| R11 | Capture generated docs as inspectable, versioned artifacts | Partial | QAF-09 | tool_framework, domain |
| **R12** | **Config agent detects consequential tools and sets approval-required by default** | **New** | **SDA-F03 (key)** | **new `risk.py` + setup_tools** |
| R13 | Skill activation injects `skill_instructions` at runtime | Partial | SDA-F02 | prompt_assembly (verify), activate_skill exists |

### Refinement loop

| ID | Requirement | Status | Stories | Target |
|----|-------------|--------|---------|--------|
| R14 | Re-run/refine a prior tool call in-thread → superseding versioned artifact | New | QAF-10 | tool_framework, domain |
| R15 | Consent-gated admin-mode handoff from a mail thread | New | QAF-11 | agent_runtime, setup_tools |
| R16 | Provenance-keyed debrief (rules.explain + inspect_assembled_prompt) | New | QAF-12 | rules.py, prompt_assembly, setup_tools |

### Tool integration

| ID | Requirement | Status | Stories | Target |
|----|-------------|--------|---------|--------|
| R17 | Generate a simple custom tool from a chat description | New | QAF-13 | setup_tools, tool_framework |
| R19 | Configurable classifier-tool generator (anyOf tag schema) + tag capture + rules-engine tag presence/absence matching + tag-driven effects | New | US-QAF-14 | classifier.py, rules.py, setup_tools, agent_runtime |
| R18 | Integrate existing stacks (MCP, imports, conversational registration) | Exists | — | setup_tools |

## Update Plan (ordered)

Ordered for dependency-light, fully testable increments first; the two self-contained, high-leverage backend items lead.

1. **R12 — Risk-based approval defaults** *(first; the key capability)*
   - New `risk.py`: pure `assess_tool_risk(definitions)` → per-tool `{requires_approval, rationale, signals}` using `side_effects`, category, and name/verb heuristics (book/pay/send/delete/transfer/charge/refund/order/cancel/purchase), safety-biased on uncertainty.
   - `SetupService.assess_tool_risk(tenant_id)` + `apply_approval_default(...)` (updates stored `ToolDefinition.requires_approval`, audited).
   - Config tool `tools_assess_risk`.
   - Tests: `tests/test_risk.py` (pure heuristics) + `test_setup_tools.py` (assess + apply round-trip).
2. **R8 — Routing policy effect** *(second; self-contained rules extension)*
   - `RoutingPolicy` model + `RuleEffects.route`; merge as scalar; validation per action; apply labels into conversation + record folder/redirect intent in metadata (mirrors `set_label`).
   - Tests in `test_rules_engine.py`.
3. R4 + R5 — Skill synthesis + change-set proposal (build on existing SkillDefinition/rule CRUD).
4. R6 — Practice/simulation harness (sandboxed replay; extends `test_rule`).
5. R7 — Atomic bundle commit + rollback.
6. R1 + R2 + R3 — Teach-by-example, requirements artifact, doc ingestion.
7. R9, R11, R14 — enrichment hook, artifact capture/versioning, in-thread re-run.
8. R15, R16 — admin handoff, provenance debrief.
9. R17 — simple custom tool generation.

**Implementing now:** items 1 and 2 (R12, R8).

## Progress

- **R12 — Done.** `src/automailic/risk.py` (pure `assess_tool`/`assess_tools`), `SetupService.assess_tool_risk` / `apply_approval_default` / `apply_risk_approval_defaults`, config tools `tools.assess_risk` + `tools.apply_approval_defaults`. Tests: `tests/test_risk.py`, `tests/test_setup_tools.py::test_config_agent_gates_consequential_tools_by_default`.
- **R8 — Done (rules + conversation application).** `RoutingAction` / `RoutingPolicy` + `RuleEffects.route` with merge-by-priority (`rules.py`); applied in `conversation_manager` (labels for apply_label/tag; folder/redirect intent recorded in `conversation.metadata["routing"]`). Tests in `test_rules_engine.py` and `test_conversation_manager.py`. Follow-up (R8b): execute `move_to_folder` / `redirect_to` through the email driver + emit `email.moved` (currently routing decision is recorded, not yet executed against the mailbox).
- **R13 — Already done (verified).** Skill activation injects the `skill_instructions` prompt layer (`prompt_assembly.py`) when `assign_skill` adds the skill to `conversation.active_skills`; `register_skill` already creates the `SKILL_INSTRUCTIONS` template. No code change needed.
- **R4 — Done.** `SetupService.synthesize_skill_proposal` builds a `{skill, activation_rule}` draft (activation rule uses `assign_skill`) with source provenance; config tool `skills.synthesize`. Test in `test_setup_tools.py::test_skill_synthesis_and_change_set_proposal`.
- **R5 — Done.** `AutomationChangeSet` model + `SkillDraft`/`PromptOverlayDraft`/`ToolBindingDraft`/`ApprovalDefaultDraft`; `SetupService.propose_change_set` / `get_change_set` / `list_change_set_summaries` (validate + persist draft, no apply); config tools `changeset.propose` / `changeset.list` / `changeset.get`.
- **R7 — Done.** `SetupService.commit_change_set` (atomic apply of rules + skills + prompt overlays + approval defaults + tool bindings, with failure-time undo and a persisted commit record) and `rollback_change_set` (restores prior state). Added `ToolRegistry.get_scope_override` / `clear_scope_override`. Config tools `changeset.commit` / `changeset.rollback`. Test: `test_setup_tools.py::test_change_set_commit_applies_atomically_and_rolls_back`.
- **R9 (core) — Done.** Forced-tool result capture: `force_tool.capture_as` stores the result under `conversation.metadata["entities"][<key>]` (`agent_runtime._capture_entity`), and `ToolRegistry.invoke_tool` exposes `entities` in every downstream tool's `ToolExecutionContext.metadata` — so "who are we talking to" is available both in the agent context and programmatically (US-ER-F03). Also fixed a latent bug: `_update_conversation_run_state` re-fetches before patching run-state fields so it no longer clobbers metadata written during the run. Test: `test_agent_runtime.py::test_force_tool_captures_resolved_entity_into_conversation`.
- **R9b / R9c — Done.** R9c: `ToolRegistry.invoke_tool` exposes the inbound email object as `ToolExecutionContext.metadata["email"]` (via `_email_metadata`), so a bring-your-own resolver receives it without bespoke mapping. R9b: `SetupService.author_entity_resolution_changeset` composes the force-on-new-conversation rule (`force_tool` + `capture_as` + `message_received`) + a resolve-then-search skill + activation rule into a draft change-set; config tool `entity.author_resolution`. Tests: `test_tool_framework.py::test_tool_context_exposes_inbound_email_object`, `test_setup_tools.py::test_entity_resolution_changeset_authoring_and_commit`.
- **R6 — Done.** Practice/simulation harness: `RulesEngine.evaluate_rule_set` (evaluate a provided rule set without persistence) + `SetupService.practice_change_set` (side-effect-free replay of a draft change-set against an example context or conversation; predicts fired rules + merged effects; optional `expected` comparison for iterate-to-target). Config tool `changeset.practice`. Test: `test_setup_tools.py::test_practice_change_set_predicts_effects_without_applying`. Follow-up (R6b): full sandboxed *agent* run with stubbed external tools (current harness simulates at the rules/effects level).
- **R1 / R2 / R3 — Done.** Teach-by-example inputs in `SetupService`: `load_example_conversation` (load a real conversation by id or subject search into a teaching corpus, read-only, with provenance) + `get_example`; `save_requirements`/`get_requirements` (structured, versioned requirements artifact, source preserved across versions); `ingest_document`/`get_document` (store extracted text as a source artifact with truncation; binary/PDF extraction delegated to caller/attachment tools). Config tools `examples.load`, `requirements.save`, `documents.ingest`. Test: `test_setup_tools.py::test_teach_by_example_inputs`.
- **R15 — Done.** Consent-gated admin-mode handoff: config/setup tools are tagged `admin` (`ADMIN_TOOL_TAG`) and gated in `ToolRegistry.get_tools_for_conversation` behind `conversation.metadata["admin_mode"]["active"]`. `SetupService.request_admin_mode` / `grant_admin_mode` (requires prior request; `admin.grant` requires approval = the operator consent) / `exit_admin_mode`, each audited via a SYSTEM_NOTE. Handoff tools (`admin.request/grant/exit`) are intentionally NOT admin-gated. Test: `test_setup_tools.py::test_admin_mode_handoff_gates_config_tools`.
- **R16 — Done.** Provenance-keyed debrief: `SetupService.summarize_run_provenance` (fired rules + activated skills + responsible prompt templates from the event timeline) and `propose_debrief_changeset` (proposes a change-set whose rule edits must target only rules that fired in the run — out-of-scope edits rejected). Config tools `debrief.summarize` / `debrief.propose` (admin-gated). Test: `test_setup_tools.py::test_debrief_is_scoped_to_responsible_rules`.
- **R19 — Done.** Classifier-tool generator with tag-driven rules: new `classifier.py` (`ClassifierSpec` → `anyOf` `{const, description}` tag schema, multi/single-label, `selected_tags`); `SetupService.generate_classifier_tool` registers a runtime classifier (tagged `classifier`, not admin) whose executor captures selected tags onto `conversation.metadata["tags"]`; config tool `classifier.generate` (admin). Rules engine gains `tag` / `missing_tag` match conditions + `RuleEvaluationContext.tags`, wired from `conversation.metadata["tags"]` at all three eval sites (tool_framework, agent_runtime, conversation_manager). `agent_runtime._apply_tag_driven_effects` re-evaluates after a forced classifier so tag-matched rules activate skills/tools in the same run. Tests: `test_classifier.py`, `test_rules_engine.py::test_tag_and_missing_tag_matching`, `test_setup_tools.py::test_classifier_generation_captures_tags`, `test_agent_runtime.py::test_classifier_tags_drive_skill_activation`.
- **R17 — Done.** Generate a simple custom tool: new `custom_tools.py` (`SimpleToolSpec`, declarative `template`/`constant` kinds only, `render_template`, `make_simple_tool_executor`); `SetupService.generate_simple_tool` (propose manifest with `register=False`, register declarative tool + store spec/provenance with `register=True`; rejects complex kinds with a recommendation to integrate an MCP/custom tool); config tool `tools.generate_custom` (admin). Generated tools tagged `generated`, not admin. Test: `test_setup_tools.py::test_generate_simple_custom_tool`.
- **R11 / R14 — Done.** Versioned artifact capture + in-thread re-run: new `artifacts.py` `ArtifactManager` — `capture` (new version of a lineage; supersedes prior, marking it `superseded`, recording `supersedes`/provenance + a SYSTEM_NOTE), `list_versions`, `current`, and `rerun` (re-invoke a tool with revised args → superseding version). Runtime tools `artifact.capture` / `artifact.list_versions` / `artifact.rerun` (not admin); wired into `RuntimeServices` + `bootstrap_tenant`. Test: `test_artifacts.py::test_artifact_versioning_and_rerun`.
- **R8b — Done.** Routing is now enacted, not just recorded: `RoutingPolicy.tool_call(message_id)` maps a route to the email-action tool (`email.move` / `email.label` / `email.forward`; `classify_only` → none), and `agent_runtime._apply_routing_effect` invokes it through the **gated** tool path (a rule can `auto_approve_tools` to let it run; otherwise it pends approval), idempotently per message, degrading gracefully if email tools aren't configured. Tests: `test_rules_engine.py::test_routing_policy_tool_call_mapping`, `test_agent_runtime.py::test_routing_effect_enacted_through_email_action_tool`.
- Run tests with `PYTHONPATH=src .venv/bin/python -m pytest -q` (package is not installed editable). Full suite: 104 passed, 1 skipped (Postgres driver).

- **T04.2 — Done.** Custom predicate evaluator implemented in `rules.py` (`_validate_custom_predicate`, `_evaluate_custom_predicate`, `_resolve_custom_field`). Supports leaf ops (`
eq`, `ne`, `contains`, `startswith`, `endswith`, `in`, `gt`, `gte`, `lt`, `lte`, `regex`, `exists`) against whitelisted fields (`sender`, `sender_domain`, `subject`, `folder`, `intent`, `thread_length`, `automation_mode`, `metadata.<key>`), plus `all`/`any`/`not` combinators. Validation runs at `RuleMatchConditions` model-validate time — malformed predicates (unknown field/op, wrong shape) raise a descriptive `ValueError`; there is no silent-False path. No `eval`/`exec`. Tests in `test_rules_engine.py` (T04.2 section).
- **T04.4 — Done.** `body_char_budget` and `inline_image_limit` moved out of `scalar_fields` in `_merge_effects` into a dedicated min-clamp block: the tightest (lowest) value across all matched rules wins, independent of priority; only rules that actually set the field contribute. TODO comment removed. Updated `test_email_repr_effects_priority_wins_merge` (renamed) to reflect new semantics; added targeted T04.4 tests.
- **T04.7 — Done.** `_merge_effects` accepts an optional `conflicts` list (threaded from `evaluate_rule_set`). When a later matched rule tries to set a `tool_argument_defaults` / `tool_context_overlays` key already set to a *different* value, a conflict dict `{field, pattern, key, kept, dropped}` is appended. `RuleEvaluationResult` gains `merge_conflicts: list[dict] = []` (default empty, all existing callers unaffected). First-writer-wins behavior unchanged. Tests in `test_rules_engine.py` (T04.7 section).

## Domain 03 Security hardening (Agent A swarm — T03.S1/S2/S3)

- **T03.S1 — Done.** MCP stdio sandbox: new `mcp_sandbox.py` (`STDIO_COMMAND_ALLOWLIST`, `validate_stdio_command`, `safe_env`); `build_mcp_server` calls `validate_stdio_command` before constructing `MCPServerStdio`, raising `MCPConnectionError` on shell metacharacters or unapproved bare commands; `tools.register` now carries `required_permission="admin"` so stdio registration is admin-gated. Threat model documented in `mcp_sandbox.py`. Tests: `tests/test_mcp_runtime.py` (injection/allowlist/happy-path), `tests/test_tool_schemas.py` (unit tests for sandbox module).
- **T03.S2 — Done.** MCP schema guard: new `mcp_schema_guard.py` (`validate_mcp_schema`, limits `MAX_SCHEMA_DEPTH=20`, `MAX_SCHEMA_SIZE=64KiB`, `MAX_REF_COUNT=32`); `list_mcp_tools` validates each tool's `input_schema` before returning it, raising `MCPConnectionError` on deeply nested, oversized, or `$ref`-cycling schemas. Tests: `tests/test_tool_schemas.py` (adversarial schemas), `tests/test_mcp_runtime.py` (integration via `list_mcp_tools`).
- **T03.S3 — Done.** Timing-safe plugin token: `validate_session_token` no longer calls `get_tenant()` before session lookup (removes early timing/error branch that leaked tenant existence); catches `PersistenceNotFoundError` from `get_config` and maps it to the same `PluginAuthenticationError("plugin session not found")` as a missing session; adds `hmac.compare_digest` of tenant prefix against stored record as a constant-time confirmation. Uniform error messages across unknown-tenant, missing-session, and expired-session paths. Tests: `tests/test_plugin_auth.py`.

## Domain 03 — T03.M1 / T03.M2 (MCP runtime hardening)

- **T03.M2 — Done.** Migrated `mcp_runtime.py` from deprecated `MCPServerStdio`/`MCPServerStreamableHTTP` to `MCPToolset` + `StdioTransport`/`StreamableHttpTransport`. `build_mcp_toolset` replaces `build_mcp_server` (kept as alias). `list_mcp_tools`/`call_mcp_tool` now use `async with toolset as active:` lifecycle. ws(s):// URLs are normalised to http(s):// for the streamable-HTTP transport. No deprecation warnings emitted.
- **T03.M1 — Done.** `McpConnectionPool` in `mcp_runtime.py`: keyed by `(tenant_id, server_id, fingerprint)`; fingerprint is a hash of connection-relevant manifest fields. Idle eviction via background task (configurable `idle_ttl`/`evict_interval`). `SetupService._make_mcp_executor` uses the pool when `mcp_pool` is injected (falls back to per-call path). `SetupService.__init__` gains optional `mcp_pool` parameter. Shutdown tears down all sessions cleanly.

## Remaining (next up)

Design-time loop (R1/R2/R3 → R4 → R5 → R6 → R7), execution (R8/R9/R12), and refinement loop (R15 admin handoff + R16 provenance debrief) are done. Still open:

- **R6b** — full sandboxed agent run for practice (the current harness simulates at the rules/effects level; this would add a stubbed-tool agent execution).
- **T03.K1/K2/K3** — Skill triggers
→rules, resource loading, REST CRUD (Agent C).

Done recently: classifier-tool g
enerator + tag-driven rules (R19); simple custom-tool generation (R17); versioned artifact capture + in-thread re-run (R11/R14); routing enactment through gated email tools (R8b); Domain 03 security hardening (T03.S1–S3) + MCP runtime hardening (T03.M1/M2).

Done recently: classifier-tool generator + tag-driven rules (R19); simple custom-tool generation (R17); versioned artifact capture + in-thread re-run (R11/R14); routing enactment through gated email tools (R8b); rules engine hardening T04.2/T04.4/T04.7.

Roadmap domains 01/02/03 closed out (lock-queue, token streaming, skill-execution ADR, widget-plugin spike). Domain 05 (mail-client features) closed out backend-only: outbound signatures (A1), real reply quoting + Markdown/HTML sanitizer (A2), provider+local contacts (B1), calendar/ICS agentic tools (B2), folder management (C1); search (D1) reworked to mailserver-backed `search.query` + RAG `search.retrieve` and actually wired into bootstrap; schedule-send (A3) deferred, spam-prompt (C2) descoped. All UI deferred to Domain 07.

Domain 06 (attachment & media) complete: PDF text (pypdf), XLSX (openpyxl), DOCX (python-docx) renderers in new `doc_render.py`; opt-in OCR (pytesseract) for images + scanned PDFs; swallowed PDF-open exception fixed; remote inline-image fetch hardened with a shared SSRF guard (`net_guard.py`, reused by the unsubscribe path) + no-redirect. New deps: pypdf/openpyxl/python-docx core, pytesseract optional.
