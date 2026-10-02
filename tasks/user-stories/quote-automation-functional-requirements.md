# Quote Automation — Functional Requirements (Subcomponent Stories)

**Purpose:** decompose the end-to-end scenario in tasks/user-stories/quote-automation-end-to-end.md into the *functional capabilities* that must exist for it to work. These stories are deliberately capability-scoped (not scenario-scoped) and most are **reusable beyond quotes** — they are motivated by the quote walkthrough but apply to any "teach → run → refine" automation.

**How to read this file:** the gap analysis below shows, per subcomponent, whether the capability already exists in the spec/tasks or is **net-new**. Only the net-new (and "extend") gaps get stories here; capabilities already covered are referenced, not restated.

**Primary phase alignment:** 7.2 (configuration agents), 2.2 (rules engine), 2.3 (agent runtime), 2.4 (prompt assembly), 4.3 (media tools), 4.4 (email actions), 4.6 (tool registration)
**Related stories:** tasks/user-stories/quote-automation-end-to-end.md (US-QAE-01…11), tasks/user-stories/ad-hoc-rules-configuration.md (US7-ARC-01, -03, -04, -05, -07, -08, -09)

---

## Scope Boundary — Integrate Domain Tools, Don't Build Them

Automailic implements **email + automation-via-chat**. Domain-specific capabilities (CRM/booking lookup, flight/stay sourcing, quote/document generation, pricing, itinerary planning, etc.) are **out of scope to build ourselves**. For anything that isn't email or chat-driven automation, the platform's job is to:

1. **Integrate with existing agentic tool stacks** — MCP servers plus imports from Claude Code / VS Code / OpenClaw / generic manifests (tasks/phase4/4.6, docs/registering-functionality.md).
2. **Integrate with the user's custom tooling** — register custom tools/MCP servers and bind them per workflow and scope.
3. **Optionally generate *simple* custom tools** — lightweight glue/wrapper tools scaffolded from a chat description (US-QAF-13), for gaps too small to justify a full MCP server.

Consequence for the stories below: wherever the quote scenario touches domain work (customer history, sourcing, document generation), Automailic supplies the **hook, binding, orchestration, artifact capture, approval, and audit** — the domain logic itself comes from an integrated or generated tool. The reframed stories (US-QAF-07, -08, -09) and the new US-QAF-13 reflect this.

---

## Gap Analysis

| # | Subcomponent the story needs | Status | Where it lives / new story |
|---|------------------------------|--------|----------------------------|
| 0 | **Configurable classifier-tool generator** whose tag outputs drive the rules engine | **Net-new** | **US-QAF-14** |
| 1 | Forced message classification (`auto.classify` / `auto.detect_intent` via `force_tool`) | **Covered** | tasks/phase4/4.5, tasks/phase2/2.2 (`force_tool`), US7-ARC-03 |
| 2 | Load an example **conversation** into the config agent's context for teaching | **Net-new** | **US-QAF-01** |
| 3 | Capture the operator's manual process as a structured, editable **requirements artifact** | **Net-new** | **US-QAF-02** |
| 4 | Turn requirements into a **coordinated change-set** across rules + prompts + tools + skills | **Net-new** | **US-QAF-03** (single-rule proposal = US7-ARC-01) |
| 5 | **Practice/simulate** the draft config against the example and iterate to a target result | **Net-new** | **US-QAF-04** (one-shot dry-run = US7-ARC-05 / `rules.test`) |
| 6 | **Atomic commit** of a multi-artifact automation bundle with shared provenance + joint rollback | **Net-new** | **US-QAF-05** (single-rule rollback = US7-ARC-05) |
| 7 | **Routing policy** as a first-class effect: folder / label / tag / classify-only / **DL redirect** | **Extend** | **US-QAF-06** (`set_label` exists; `email.move`/`email.label` exist as tools) |
| 8 | Pre-start hook that calls an **integrated** lookup tool for customer resolution + history (we own the hook, not the CRM) | **Net-new** (hook) | **US-QAF-07** (identity-resolution 1.3 is message/thread identity only; lookup is an integrated tool) |
| 9 | Register + **bind the user's existing sourcing tools** (flights/stays) to a workflow with contextual query defaults | **Extend** | **US-QAF-08** (registration = 4.6; contextual defaults = US7-ARC-09; no Automailic-built sourcing tool) |
| 10 | Capture + inspect + version a quote/document artifact **produced by an integrated/generated tool** | **Net-new** (capture) | **US-QAF-09** (4.3 reads/acts on existing docs; generation is delegated, not built) |
| 11 | Render the full **automation run timeline** (email → classify → move → sourcing → artifact) | **Covered** | tasks/phase6/6.1 (widgets exist), spec §13 |
| 12 | **Re-run / refine a prior tool call** in-thread → superseding versioned artifact | **Net-new** | **US-QAF-10** (6.1 has a retry button only) |
| 13 | **Consent-gated admin-mode handoff** from a live mail thread to config scope | **Net-new** | **US-QAF-11** (7.1/7.2 have *separate* config conversations, no handoff) |
| 14 | **Debrief refinement keyed to a run's provenance** (edit the exact rules/prompt layers that drove it) | **Net-new** | **US-QAF-12** (promote-to-rule = US7-ARC-04; prompt versioning = 2.4) |
| 15 | Integrate existing tool stacks / custom tooling (MCP, imports, conversational registration) | **Covered** | tasks/phase4/4.6, docs/registering-functionality.md, US7-ARC-* |
| 16 | **Generate a *simple* custom tool** from a chat description | **Net-new** | **US-QAF-13** (4.6 covers import/registration, not generation) |

---

## Group A — Design-Time: Teach an Automation by Example

### US-QAF-01: Load an Example Conversation into the Configuration Context

As the configuration agent, I want to locate and load a complete real conversation into my working context so that the operator can teach an automation against a concrete example.

**Acceptance criteria**

- A config-scoped tool resolves an example by reference: by `Conversation-ID`/`Message-ID`, by subject search, or by an agent-run search over recent mail; ambiguous matches are disambiguated with the operator.
- The tool loads **all messages/events** in the resolved conversation (reusing message-reading tools, 4.1) and attaches them as a labeled teaching corpus distinct from normal mail-thread context.
- The loaded example is recorded with provenance (which conversation, when, by whom) so later practice and refinement can cite it.
- Loading the example is read-only and never mutates the source conversation or its live automation state.

*Enables US-QAE-02. Builds on tasks/phase4/4.1, tasks/phase2/2.1, tasks/phase7/7.2.*

### US-QAF-02: Capture the Operator's Manual Process as a Structured Requirements Artifact

As the configuration agent, I want to elicit the operator's manual workflow and record it as an editable structured artifact so that tacit process becomes explicit, reviewable input to configuration.

**Acceptance criteria**

- The agent elicits and stores, as discrete editable fields, at least: counterparty identification (new vs. returning + where history lives), intent/type, sourcing systems, itinerary method, preference questions, known-customer facts + their source, output-generation tool(s), and the desired classification/routing rule.
- The captured requirements are persisted as a first-class artifact (versioned, attributable) separate from the rules/prompts they will later produce.
- The operator can edit, annotate, or discard fields before any configuration is generated.
- Each requirement field can carry a link back to the supporting evidence in the example corpus (US-QAF-01).

*Enables US-QAE-03. Builds on tasks/phase7/7.2.*

### US-QAF-03: Propose a Coordinated Change-Set Across Rules, Prompts, Tools, and Skills

As the configuration agent, I want to translate a requirements artifact into one coordinated, reviewable change-set spanning rules, prompt layers, tool/skill bindings, and routing so that an automation is proposed as a single coherent unit rather than disconnected edits.

**Acceptance criteria**

- The agent emits a single change-set proposal that may include: `RuleDefinition`(s), `prompt_overlay`/`assign_prompt` changes, tool/skill enablement and bindings, contextual tool defaults, and the routing/classification effect.
- The proposal distinguishes forced classification + routing from prepared-work behavior, and shows how the pieces interact (which rule injects which overlay, enables which tool).
- Nothing is mutated until approval; the change-set is editable as a unit and per-item (extends single-rule proposal US7-ARC-01).
- The proposal carries provenance linking it to the requirements artifact and example corpus.

*Enables US-QAE-04. Builds on tasks/phase2/2.2, tasks/phase2/2.4, tasks/phase4/4.6, tasks/phase7/7.2.*

### US-QAF-04: Practice a Draft Automation by Simulation Until It Hits the Target

As the configuration agent, I want to replay the example corpus through a draft change-set, evaluate the output against the operator's desired result, and iterate so that the automation is validated before it touches live mail.

**Acceptance criteria**

- A practice harness executes a draft change-set against the loaded example in an **isolated/sandboxed run** that produces no outbound side effects (no real sends, moves, or external writes) — external/consequential tools are stubbed or mocked.
- Each practice iteration captures the simulated timeline (forced classify, routing, sourcing calls, generated artifact) and a comparison against the operator's stated target outcome.
- The agent can adjust the draft (prompts/rules/defaults) and re-run, and the operator can inspect what changed between iterations and why (reusing `inspect_assembled_prompt` and `rules.explain`).
- Practice runs are clearly marked as simulations in the timeline/audit and never count as real automation activity.

*Enables US-QAE-05. Builds on tasks/phase2/2.3, tasks/phase2/2.2 (`rules.test`/`dry_run_rule`), tasks/phase2/2.4, tasks/phase7/7.2. Extends one-shot dry-run (US7-ARC-05) into an iterating, side-effect-free practice loop.*

### US-QAF-05: Commit an Automation Bundle Atomically with Joint Rollback

As an operator, I want an approved change-set committed as one atomic automation bundle so that partial/inconsistent configuration can never go live and the whole automation can be rolled back together.

**Acceptance criteria**

- Commit applies all items in the change-set atomically (all-or-nothing); a failure on any item aborts the whole commit with a clear diagnostic.
- The committed bundle is recorded as a named automation with shared provenance (originating example, requirements artifact, approver, rationale) across all its rules/prompts/tools/skills.
- Rollback restores the entire bundle to its prior known-good state in one action (extends single-rule rollback US7-ARC-05).
- The bundle is exportable/importable as a unit (consistency with US8-ARC-10).

*Enables US-QAE-06. Builds on tasks/phase2/2.2, tasks/phase7/7.2.*

---

## Group B — Execution Primitives

### US-QAF-06: Routing Policy as a First-Class Rule Effect

As an operator, I want classification to drive a configurable routing policy — move to folder, apply label/tag, redirect/copy to a distribution list, or classify-only — so that quotes land where my process expects without hand-wiring tool calls.

**Acceptance criteria**

- The rules engine supports a routing effect expressing at least: `move_to_folder`, `apply_label`/`tag`, `redirect_to` / `copy_to` a distribution list or address, and `classify_only` (no movement).
- The routing effect resolves to the appropriate underlying actions (`email.move`, `email.label`, forward/redirect) through the normal tool + approval boundary, and records that the action came from a rule (consistency with US7-ARC-08).
- DL redirect/copy honors the shared-service and approval model and is auditable as a distinct event in the timeline.
- Routing config is previewable in dry-run/practice (US-QAF-04) before commit.

*Enables US-QAE-07. Extends tasks/phase2/2.2 (`set_label` only today) and tasks/phase4/4.4 (`email.move`/`email.label` tools).*

### US-QAF-07: Pre-Start Enrichment Hook That Calls an Integrated Lookup Tool

As the platform, I want a pre-start hook that can invoke an **integrated/registered** tool to resolve the counterparty and pull their history, then inject the result into context, so that the agent reasons with customer context from the first turn — without Automailic implementing any CRM/booking connector itself.

**Acceptance criteria**

- The pre-agent hook is configured to call a **registered tool** (MCP / custom / generated, per US-QAF-08 / US-QAF-13 / 4.6) for counterparty resolution + history; Automailic provides the hook lifecycle and context mapping, not the lookup logic.
- The hook maps the tool's result into context via `inject_context`, exposing new-vs-returning status, confidence, and the underlying result as an addressable, inspectable artifact (not opaque text).
- Which tool, which inputs, and which fields to inject are configurable per tenant/workflow and bindable from the change-set (US-QAF-03); if no lookup tool is configured or healthy, the hook degrades gracefully with a clear note and the run continues.
- Resolution + enrichment are recorded as inspectable events and respect tenant data-isolation and the non-private-comms boundary.

*Enables US-QAE-03 and US-QAE-07. Net-new = the pre-start hook mechanism + context mapping; the CRM/booking lookup itself is an integrated tool (out of scope to build). identity-resolution (tasks/phase1/1.3) is message/thread identity, not customer identity. Builds on tasks/phase2/2.2 (`inject_context`), tasks/phase4/4.6, spec §6 pre-agent hooks.*

### US-QAF-08: Bind the User's Existing Sourcing Tools to a Workflow with Contextual Query Defaults

As an operator, I want the flight/stay sourcing services **I already use** registered and bound to the quote automation with sensible default queries so that sourcing runs automatically from the right inputs — using my tools, not ones Automailic reimplements.

**Acceptance criteria**

- Sourcing tools/MCP servers (the operator's existing or integrated ones) are registered and health-checked through the existing registration system (4.6) and bound to the automation bundle (US-QAF-05) at the chosen scope. Automailic ships no sourcing tool of its own.
- The bundle supplies contextual default inputs for sourcing calls derived from the matched message/customer context (consistency with US7-ARC-09), with both rule-supplied defaults and final resolved inputs visible in dry-run/live widgets.
- High-impact or paid sourcing calls remain subject to the approval boundary and rate limits; sourcing failures surface as adaptable tool errors rather than aborting the run.

*Enables US-QAE-07. Extends tasks/phase4/4.6 and US7-ARC-09 (no net-new mechanism; this is the workflow binding + defaults story). Per the Scope Boundary, sourcing logic is integrated, never built.*

### US-QAF-09: Capture Generated Documents as Inspectable, Versioned Artifacts

As the platform, I want the output of an **integrated (or generated) document tool** captured as a first-class artifact with full provenance so that the operator can review the quote, spot mistakes, and re-run it — without Automailic implementing a document/quote generator itself.

**Acceptance criteria**

- When an integrated document/quote tool runs (e.g. the operator's existing doc tool, a Docs/Slides MCP, or a simple custom tool per US-QAF-13), its output is recorded as an inspectable artifact in the timeline showing the tool used, the template/preset requested, the inputs supplied, and the resolved output.
- The template/preset and inputs are captured as structured provenance so context-driven mismatches are detectable (e.g. "Disney template, no Disney booking" per US-QAE-08) — Automailic surfaces the mismatch; the template logic itself lives in the integrated tool.
- Artifacts are versioned: re-running with changed inputs/template (US-QAF-10) produces a new version that supersedes but does not erase the prior one.
- Artifact capture is side-effect-free in practice mode (US-QAF-04) and integrates with the existing media tooling/OAuth model (4.3) when the artifact lives on an external doc surface.

*Enables US-QAE-07 and US-QAE-08. Reframed from "generate documents" to "capture/inspect/version artifacts produced by integrated tools" per the Scope Boundary. Builds on tasks/phase4/4.3 and tasks/phase6/6.1 (draft artifact widget). Domain document generation is out of scope.*

---

### US-QAF-14: Configurable Classifier-Tool Generator with Tag-Driven Rules

As an operator, I want the config agent to generate a classifier tool from a set of labelled classes so that inbound mail is tagged by the AI and those tags drive automation through the rules engine.

**Acceptance criteria**

- The config agent generates a classifier tool from a spec of classes — each a `{tag, description}` — producing a JSON Schema where the tag selection is an `anyOf` of `{const: <tag>, description: <desc>}` options (multi-label by default), so the schema documents both the tag and what it means and prompts the AI to call the tool with the applicable tags.
- The generator is a config (admin) capability; the *generated* classifier is a normal runtime tool that can be **forced by the rules engine** (`force_tool`) on inbound mail.
- When the classifier runs, the selected tags are captured onto the conversation so their presence/absence is durable and inspectable.
- The rules engine can match on tag **presence** and **absence**, so a tag can, for example, require a specific skill to be active, change routing, or gate tools — re-evaluated after the classifier runs.
- Tags are distinct from provider labels; they are AI-derived classifications usable as first-class rule inputs.

*Net-new. Builds on tasks/phase2/2.2 (rules engine, `force_tool`, `assign_skill`), tasks/phase4/4.5 (classification), tasks/phase4/4.6 (tool registration). Generalizes the tagging mechanism explored for routing/entity work.*

---

## Group C — Refinement Loop

### US-QAF-10: Re-run and Refine a Prior Tool Call In-Thread

As an operator, I want to correct a result by asking the agent in chat to adjust and re-run a previously executed tool call so that I get an acceptable artifact without leaving the conversation.

**Acceptance criteria**

- From a completed tool-call/artifact event, the agent can re-invoke that tool with operator-described argument changes, producing a **superseding** result that references the original (version lineage preserved).
- The correction conversation, the changed arguments, and the new artifact version are all recorded in the timeline/audit; the prior version remains inspectable.
- Re-run honors the approval boundary for any consequential effects and does not duplicate already-applied side effects (idempotency where feasible).
- The thread UI surfaces the artifact's version history and which version is current (extends the 6.1 tool-call retry + draft-version affordances).

*Enables US-QAE-09. Builds on tasks/phase2/2.3, tasks/phase4 (tool framework), tasks/phase6/6.1.*

### US-QAF-11: Consent-Gated Admin-Mode Handoff from a Live Mail Thread

As an operator, I want the mail-thread agent to be able to hand off into admin/configuration mode only with my explicit consent so that configuration changes happen intentionally and within a clear boundary.

**Acceptance criteria**

- The mail-thread agent can request an admin-mode handoff; the switch occurs only on explicit operator acceptance and is rejectable.
- Admin/configuration-scoped tools (rules/prompts/tools editing) become available **only** after the handoff; normal mail-thread runs cannot reach them (enforces the 7.1/7.2 admin tooling boundary).
- The mode switch is a visible, distinct event in the timeline (who initiated, who consented, when) and there is a clear, audited path back to normal mail-thread mode.
- The handoff carries the originating conversation as context so the debrief (US-QAF-12) can act on the right run, while preserving tenant isolation and the non-private boundary.

*Enables US-QAE-10. Net-new: tasks/phase7/7.1 and 7.2 define separate config conversations but not an in-thread, consent-gated escalation. Builds on tasks/phase2/2.3, tasks/phase6/6.1.*

### US-QAF-12: Refine the Exact Rules and Prompts That Drove a Run (Provenance-Keyed Debrief)

As an operator, I want my debrief feedback to update precisely the rules and prompt layers responsible for an observed run so that corrections are targeted and unrelated configuration is untouched.

**Acceptance criteria**

- Given a specific run, the system identifies the responsible configuration — which rules fired and which prompt layers/overlays applied — using existing provenance (`rules.explain`, `inspect_assembled_prompt`, run-started matched-rules metadata).
- The debrief proposes edits scoped to exactly those artifacts, shown as editable proposals before commit (consistency with US7-ARC-01), and explicitly excludes unrelated config.
- Committed refinements carry provenance back to the originating conversation/run and debrief, are auditable, and are rollback-able (consistency with US7-ARC-04/05).
- New heuristics that have no existing home (no rule/overlay covered them) are surfaced as additive proposals rather than silently dropped.

*Enables US-QAE-11. Builds on tasks/phase2/2.2 (`rules.explain`), tasks/phase2/2.4 (`inspect_assembled_prompt`, prompt versioning), tasks/phase7/7.2.*

---

## Group D — Tool Integration & Generation (Platform Boundary)

Per the Scope Boundary, the platform integrates domain tools rather than building them. The integration mechanism itself — MCP servers, imports from Claude Code / VS Code / OpenClaw / manifests, and conversational registration — is already specified (tasks/phase4/4.6, docs/registering-functionality.md, US7-ARC-* / 7.2) and is treated as **Covered**. The one net-new capability here is *generating* simple custom tools.

### US-QAF-13: Generate a Simple Custom Tool from a Chat Description

As an operator, I want the configuration agent to generate a *simple* custom tool from a plain-language description so that small capability gaps can be filled without standing up a full MCP server or writing one myself.

**Acceptance criteria**

- From a chat description, the agent can scaffold a simple custom tool — name, description, input/output schema, and a constrained implementation (e.g. an HTTP call, a templated transform, or glue over already-registered tools) — and register it through the existing tool-registration path (4.6).
- The generated tool's manifest, schema, `side_effects` flag, and approval default are shown for review before registration; nothing is registered until approved.
- Generated tools are sandboxed, health-checked, scoped, and audited exactly like imported tools, and carry provenance noting they were agent-generated and from which description.
- The agent recognizes when a need is too complex for a simple generated tool and recommends integrating an existing MCP server / custom tool instead (rather than generating something brittle).

*Net-new. Builds on tasks/phase4/4.6 and docs/registering-functionality.md (which cover import/registration but not generation). Underpins US-QAF-07/-08/-09 when no off-the-shelf tool exists.*

---

## Coverage Notes (deliberately not given their own stories)

These are required by the scenario but already specified; they are referenced above rather than duplicated. Flag if you want any promoted to a standalone story:

- **Forced classification** (`auto.classify` / `auto.detect_intent` invoked via `force_tool`) — tasks/phase4/4.5, tasks/phase2/2.2, US7-ARC-03.
- **Automation start mode** (`message_received`) so quotes prepare on arrival — US7-ARC-07, tasks/phase2/2.2.
- **Tool approval posture / contextual defaults** — US7-ARC-08, US7-ARC-09, tasks/phase2/2.2.
- **Run timeline rendering** of every event type (email, reasoning, tool calls, move, artifact, approval) — tasks/phase6/6.1, spec §13.
- **MCP/tool registration + health** mechanism underlying US-QAF-08 — tasks/phase4/4.6.
- **Integrate existing tool stacks / custom tooling** (install MCP, import from Claude Code / VS Code / OpenClaw / manifests, conversational registration, per-scope enablement) — docs/registering-functionality.md, tasks/phase4/4.6, US7-ARC-*.
- **Prompt layering/versioning** mechanism underlying US-QAF-12 — tasks/phase2/2.4.
