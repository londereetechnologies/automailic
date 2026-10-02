# Entity Resolution on Inbound Mail

**Primary phase alignment:** 7.2 (configuration agents), 2.2 (rules engine — `force_tool` / `assign_skill`), 2.3 (agent runtime — pre-start forced tools), 4.6 (tool registration), 4.1 (message reading / email tool context)
**Secondary phase alignment:** 2.4 (prompt assembly — `inject_context`), 4.5 (forced classification)
**Related tasks:** tasks/phase7/7.2-configuration-agents.md, tasks/phase2/2.2-rules-engine.md, tasks/phase2/2.3-agent-runtime.md, tasks/phase4/4.6-tool-registration.md, tasks/phase4/4.1-message-reading-tools.md
**Related stories:** tasks/user-stories/quote-automation-functional-requirements.md (US-QAF-07 pre-start enrichment hook, US-QAF-13 generate/register tools), tasks/user-stories/skill-authoring-and-approval-gating.md (US-SDA-*)

This is the concrete driver for the **pre-start enrichment hook** (US-QAF-07 / requirement R9): resolve *who we are talking to* on every inbound conversation, using the customer's own resolver code, and make the answer available both in the agent's context and programmatically to downstream tools.

## Persona and Background

The operator is a **brokerage** with an **incomplete rolodex**. Customers frequently email from unknown addresses on the firm's domain, and third parties (assistants, lawyers, family offices) often contact the brokerage on a customer's behalf. The firm already has an internal customer system with an API.

The operator supplies the config agent with a **Python script** exposing:
- `resolve(email_metadata) -> customer | list[candidate_customers]` — resolves the counterparty from an email metadata object, or returns possible matches.
- `search_organizations(details) -> list[org_profiles]` — looks up known organizations by details and returns their profiles.

## Scope and Assumptions

- Setup, Gmail integration, SSO are out of scope (setup stories).
- **Domain tools are integrated, not built** (Scope Boundary in the QAF file): the resolver/search logic is the firm's code behind their API; Automailic registers it as a tool, forces it, and maps its result into context — it does not implement customer resolution.
- The email object is already exposed through the email tool-calling context (4.1), so the resolver tool can receive it without bespoke plumbing.

---

## Epic A — Author Entity Resolution (Configuration)

### US-ER-01: Register the Supplied Resolver and Search as Tools

As an operator, I want my resolver/search Python script registered as tools so that the agent can call my internal customer system.

**Acceptance criteria**

- The config agent registers `resolve` and `search_organizations` as custom tools through the existing registration path (4.6), with validated input/output schemas.
- The resolver tool is wired to receive the inbound email metadata object already available in the email tool-calling context (4.1) — the operator does not hand-map fields.
- Registered tools are health-checked, scoped, and audited like any integrated tool.

### US-ER-02: Author a Resolve-then-Search Skill

As an operator, I want a skill that resolves the counterparty and, if unresolved, searches organizations so that ambiguous senders still get identified.

**Acceptance criteria**

- The config agent authors a skill whose instructions: call the resolver with the email object; if it returns a single customer, record it; if it returns candidates or nothing, call `search_organizations` and present/record the best match or candidate set.
- The skill and its activation are proposed as part of a change-set (US-QAF-03) and committed atomically (US-QAF-05).

### US-ER-03: Force Resolution on Inbound Mail That Starts a New Conversation

As an operator, I want resolution forced on every inbound message that starts a new conversation so that identity is established before the agent reasons or acts.

**Acceptance criteria**

- A rule forces the resolver tool on inbound mail that starts a **new conversation** (first message in a thread), as a pre-agent step (`force_tool`, `message_received`).
- The forced call is idempotent per conversation (not re-run on every message).
- The forced resolution is visible in the timeline/audit.

---

## Epic B — Run: Identify the Counterparty

### US-ER-04: Resolve or Search, Then Expose the Entity Everywhere

As the platform, I want the resolved entity captured and exposed both in the agent's context and programmatically to downstream tool calls so that every later step knows who we are talking to.

**Acceptance criteria**

- On inbound new-conversation mail, the forced resolver runs with the email object; its result (resolved customer, candidate list, or none) is recorded.
- If unresolved, the resolve-then-search skill runs `search_organizations` and records the outcome.
- The resolved entity is injected into the agent's prompt context ("who are we talking to") **and** captured into conversation state so downstream tool calls receive it programmatically via their execution context.
- Unresolved/ambiguous cases are represented explicitly (candidates + confidence) rather than silently empty.

---

## Net-New Functional Requirements

| Capability | Status | Story | Target |
|------------|--------|-------|--------|
| Register a user-supplied resolver/search function as a custom tool that receives the inbound email object | Extend | US-ER-F01 | tool_framework, setup_tools (overlaps US-QAF-13/R17) |
| Force entity resolution on inbound **new-conversation** mail with search fallback | Covered (compose) | US-ER-F02 | `force_tool` + `thread_length`/`message_received` + skill (R4/R5/R7) |
| Capture the resolved entity and expose it in **both** agent context and programmatic tool-execution context | New | US-ER-F03 | agent_runtime, tool_framework (this is the core of R9) |

### US-ER-F01: Register a Bring-Your-Own Resolver as a Tool

As the platform, I want to register an operator-supplied resolver/search callable as a custom tool that receives the inbound email metadata object so that identity resolution uses the firm's own logic.

**Acceptance criteria**

- A custom tool can be registered from an operator-supplied callable with validated input (email metadata object) and output (customer | candidates | org profiles) schemas (4.6 / US-QAF-13).
- The tool receives the inbound email object from the email tool-calling context without bespoke per-tool mapping.
- Registration is audited; the tool is scoped and health-checked like any integrated tool.

### US-ER-F02: Force Pre-Start Resolution on New Conversations with Search Fallback

As an operator, I want resolution forced as a pre-agent step on new-conversation inbound mail, with a search fallback, so that identity is established before any downstream reasoning.

**Acceptance criteria**

- A rule matching new-conversation inbound mail forces the resolver tool before the first agent turn, idempotently per conversation.
- A skill drives the fallback: resolve → if unresolved, `search_organizations`.
- Composed from existing primitives (`force_tool`, `thread_length`/`message_received`, `assign_skill`) and delivered via a committed change-set.

### US-ER-F03: Capture and Expose the Resolved Entity (Context + Programmatic)

As the platform, I want a forced resolver tool's result captured into conversation state and exposed to downstream tool calls so that "who are we talking to" is available both to the agent and programmatically.

**Acceptance criteria**

- A forced tool can declare that its result is captured under a named entity key in conversation state.
- The captured entity is available to the agent (via the tool-result/context surface) and is passed to downstream tool executions in their execution context (so a downstream tool can read the resolved customer without re-resolving).
- Capture is idempotent with the forced call and auditable; unresolved results are captured explicitly (not dropped).

*This is the core of requirement R9. Builds on tasks/phase2/2.3 (forced tool execution) and tasks/phase4 (tool execution context).*
