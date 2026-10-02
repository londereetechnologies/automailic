# Config Resolution Model (Domain 10 §6 / T14.G1–G3)

> **Status: frozen — v0 release contract (2026-06-26).**  
> This document is the single source of truth for the layered config model and audit mode.
> Changes to the resolution cascade require updating this doc and the golden tests in
> `tests/test_config_resolution.py` simultaneously.

---

## 1. Overview

Automailic uses a **three-scope, two-plane** config model.  Every automation rule,
tool override, and prompt assignment belongs to exactly one *scope* and is evaluated
on exactly one *plane*.  The scope determines who may write the config; the plane
determines which agent context consumes it.

---

## 2. Scopes (ownership boundaries)

| Scope    | `RuleScopeKind` | Owner            | Write authority           |
|----------|----------------|------------------|---------------------------|
| GLOBAL   | `"global"`     | Org / platform   | `org_admin` role          |
| MAILBOX  | `"mailbox"`    | Shared mailbox   | `mailbox_admin:<id>` role |
| USER     | `"user"`       | Individual user  | Self-owned (no role gate) |

Authority is checked by `authz.can_write_scope(roles, scope, actor_user_id=...)`:
- `org_admin` is a config superuser — may write every scope.
- A `mailbox_admin:<id>` holder may write that mailbox's scope only.
- Any user may write their own USER scope; no one else's.
- `authz.required_permission_for_scope(scope)` returns the per-call permission string
  a gated tool must carry (`"config.global"` or `"config.mailbox.<id>"`).

---

## 3. Planes (evaluation contexts)

### 3.1 Orchestration plane

**Entry-point:** `RulesEngine.evaluate_orchestration(ctx, mailbox_id=...)`  
**Canonical:** `RulesEngine.resolve_config_cascade(ctx, plane="orchestration", mailbox_id=...)`

**Scope union:** GLOBAL + MAILBOX.  USER rules are **never** included.

Used by the shared/personal agentic run (`AgentRuntime._evaluate_runtime_rules`).  
Produces run-shaping effects: prompt assignment, model selection, tool enable/disable,
`tool_argument_defaults`, classifier activation, `force_tool`, `require_approval`.  
Also produces a proposed inbox action (`OrchestrationHandoff`) for the inbox plane to consume.

**Narrower wins:** within the scope union, the priority cascade applies — higher
`RuleDefinition.priority` wins for scalar effects; equal priority resolves by
`created_at` (later creation wins).  A MAILBOX-scoped rule at `priority=100` beats
a GLOBAL rule at `priority=50` for a given scalar; a GLOBAL rule at `priority=200`
beats a MAILBOX rule at `priority=100`.  Scope kind is NOT a tiebreaker — priority is.

### 3.2 Inbox plane

**Entry-point:** `RulesEngine.evaluate_inbox(ctx, mailbox_id=..., user_id=..., handoff=...)`  
**Canonical:** `RulesEngine.resolve_config_cascade(ctx, plane="inbox", mailbox_id=..., user_id=..., handoff=...)`

**Scope union:** GLOBAL + MAILBOX + USER.  The full scope set.

Used by the deterministic inbox pass (`ConversationManager.apply_inbox_pass`).  
Effects are restricted to the inbox plane by `restrict_to_inbox_plane()`:  
`route`, `set_label`, `set_priority`, `notify`, `escalate`, `start_global_orchestration`,
`start_user_orchestration`.  Run-shaping effects (prompt, model, tool config) are
stripped — the inbox pass is token-free and never shapes the LLM run.

**Inbox may override orchestration proposals:**  
The `handoff` parameter carries the orchestration plane's `proposed_route`.  If no
inbox rule sets a route of its own, `proposed_route` is applied as-is.  If an inbox
rule (MAILBOX or USER) sets a `route`, it wins — narrower scope can override the org's
proposal.

**Narrower wins (USER over MAILBOX over GLOBAL):** same priority cascade as the
orchestration plane, but USER rules can participate and win for inbox-plane effects.

---

## 4. Tool config layering

Within any resolved scope set the effective tool configuration is the **merge** of all
matched rules' effects:

| Effect | Merge strategy |
|--------|---------------|
| `enable_tools` | Additive — union across all matched rules |
| `disable_tools` | Additive — union across all matched rules |
| `tool_argument_defaults` | First-writer-wins per `(tool-glob, arg)` key pair |
| `tool_context_overlays` | First-writer-wins per `(tool-glob, arg)` key pair |
| `require_approval` | Highest-priority matched rule wins (scalar merge) |
| `auto_approve_tools` | Additive — union across all matched rules |

`ToolRegistry.get_tools_for_conversation` consumes the merged effects via the runtime
rule evaluation result.  `ToolRegistry._scope_enabled` additionally checks per-scope
override records written by `enable_tool`/`disable_tool` (conversation > mailbox >
global override precedence, independent of rules).

**USER capability ceiling:** USER-scope rules may only carry inbox-plane effects.
Orchestration-plane effects (`assign_prompt`, `assign_model`, `force_tool`, etc.) on
a USER-scope rule raise `ValueError` at authoring time via `validate_scope_ceiling`.
Exception: a USER-scope rule carrying `start_user_orchestration=True` may also carry
classifier-selection effects (`run_classifiers`, `skip_classifiers`) — these run inside
the user's personal fork, not the shared run.

---

## 5. Audit mode (T14.G2 — config-proposal-first)

Audit mode is a named, per-conversation, per-actor agent mode that makes all config
proposals **authority-bounded** rather than authority-blocked:

| Scenario | Without audit mode | With audit mode |
|----------|-------------------|-----------------|
| USER proposes a GLOBAL rule change | `ToolValidationError` | Becomes a pending change-set draft, approval-gated to an `org_admin` holder |
| USER proposes a MAILBOX rule change | `ToolValidationError` | Pending change-set, routed to `mailbox_admin:<id>` |
| USER proposes a USER-scope change (self) | Applied directly | Applied directly (same) |
| `org_admin` proposes any scope | Applied directly | Applied directly (same) |
| Declarative-only tool add (USER scope) | Applied directly | Applied directly (same) |

### 5.1 Activation

```
audit.enter  →  operator approves the blocked tool call  →  audit mode active
audit.exit   →  returns to normal mail-thread mode
```

`audit.enter` is tagged `admin_handoff` (hidden on inherently-privileged surfaces)
and is approval-gated (`side_effects=True, required_permission="admin"`).  Operator
approval IS the consent — same pattern as `admin.enter`.  Both modes can be active
simultaneously (admin mode for direct config writes, audit mode for proposal-first).

### 5.2 Implementation

- `conversation.metadata["audit_mode"]` — the mode record (`active`, `actor_user_id`, etc.)
- `setup.admin_scope.conversation_audit_mode_active(metadata)` — predicate
- `tool_framework.conversation_audit_mode_active(conversation)` — predicate
- `SetupService.enter_audit_mode` / `exit_audit_mode` — the mode lifecycle
- `SetupService.check_scope_write_authority_for_audit(tenant_id, scope, actor_user_id=...)`:  
  Returns `{"allowed": True}` or `{"allowed": False, "required_permission": str}`.  
  Callers in audit mode use this instead of `_check_scope_write_authority` to convert
  an authority-blocked write into a pending change-set (via `propose_change_set`).

### 5.3 Authority-boundary invariants (tested in `test_config_resolution.py`)

1. **USER cannot silently override GLOBAL** — without audit mode a `ToolValidationError`
   is raised; with audit mode, `check_scope_write_authority_for_audit` returns
   `allowed=False`, and the caller routes the change to a pending change-set.
2. **`org_admin` can write every scope** — `can_write_scope` returns `True`.
3. **`mailbox_admin:<id>` can write that MAILBOX** but not GLOBAL or another MAILBOX.
4. **Declarative-only adds are USER-scoped** — `effective_allow_user_tools_policy`
   returns `"declarative_only"` (the default); USER may add declarative tools without
   any permission gate.
5. **Audit-mode requests ride the approval gate** — `pending_approval` status pending
   change-sets are committed only through the `changeset.commit` tool, which checks
   authority on commit.

---

## 6. Canonical resolver

```python
from automailic.rules import RulesEngine, RuleEvaluationContext

result = await engine.resolve_config_cascade(
    context,                # RuleEvaluationContext
    plane="orchestration",  # or "inbox"
    mailbox_id="mbx_id",
    user_id=None,           # only meaningful for plane="inbox"
    handoff=None,           # OrchestrationHandoff, only for plane="inbox"
)
# result.merged_effects — the effective merged RuleEffects for this plane
```

`resolve_config_cascade` delegates to `evaluate_orchestration` / `evaluate_inbox` but
is the preferred call-site because its docstring embeds the full contract and its
`ValueError` on unknown plane acts as a compile-time guard against typos.

---

## 7. File index

| Concern | File |
|---------|------|
| Scope kinds + `RuleScope.applies_to` | `domain.py` |
| `evaluate_orchestration` / `evaluate_inbox` / `resolve_config_cascade` | `rules.py` |
| `validate_scope_ceiling` / `restrict_to_inbox_plane` | `rules.py` |
| `can_write_scope`, `required_permission_for_scope`, `allow_user_tools` policy | `authz.py` |
| Tool config layering: `enable_tool`, `disable_tool`, `_scope_enabled`, `get_scope_override`, `tool_argument_defaults` | `tool_framework.py` |
| `conversation_admin_mode_active` / `conversation_audit_mode_active` | `tool_framework.py` |
| `enter_audit_mode` / `exit_audit_mode` / `check_scope_write_authority_for_audit` | `setup/admin_scope.py`, `setup/changesets.py` |
| `admin.enter` / `admin.exit` / `audit.enter` / `audit.exit` tool definitions | `setup/tool_registration.py` |
| Golden tests | `tests/test_config_resolution.py` |
