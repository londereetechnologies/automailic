# Skill Authoring from a Document + Risk-Based Approval Gating

**Primary phase alignment:** 7.2 (configuration agents), 2.4 (prompt assembly — skill instructions), 4.6 (skill registration), 2.2 (rules engine — `assign_skill` / `require_approval`), 2.3 (agent runtime — approval flow)
**Secondary phase alignment:** 4.2 (attachment tools — document extraction), 4.5 (forced classification), 2.5 (tool framework), 6.1 (thread panel — approval widgets)
**Related tasks:** tasks/phase7/7.2-configuration-agents.md, tasks/phase2/2.4-prompt-assembly.md, tasks/phase4/4.6-tool-registration.md, tasks/phase2/2.2-rules-engine.md, tasks/phase2/2.3-agent-runtime.md, tasks/phase4/4.2-attachment-tools.md, tasks/phase4/4.5-forced-automation-tools.md, tasks/phase6/6.1-thread-panel.md
**Related stories:** tasks/user-stories/quote-automation-end-to-end.md (US-QAE-*), tasks/user-stories/quote-automation-functional-requirements.md (US-QAF-01…13), tasks/user-stories/ad-hoc-rules-configuration.md (US7-ARC-03, -07, -08, -09)

This is a second end-to-end scenario for the same travel-agency persona, focused on a different design path: **authoring a skill from a training document** and **letting the config agent gate risky actions behind operator approval by default**. The scenario is concrete (booking travel) but the capabilities are reusable for any consequential workflow. Where steps overlap the quote scenario (practice, commit, run-timeline inspection), this file cross-references rather than restating.

## Scope and Assumptions

- Setup, persistence, Gmail integration, SSO, and the shared-service org model are out of scope here (see setup stories).
- The operator has the config/admin agent surface and the in-Gmail plugin UI.
- **Domain tools are integrated, not built** (see Scope Boundary in tasks/user-stories/quote-automation-functional-requirements.md): the actual booking tools are the operator's existing/integrated tools (MCP / custom / generated). Automailic owns the skill authoring, classification, prompt injection, approval gating, orchestration, and audit — not the booking logic.
- **Key point of this story:** the config agent identifies which tool calls perform risky/consequential actions and configures those tools to **require operator approval by default**.

---

## Epic A — Author the "Book Travel" Skill from a Training Document

### US-SDA-01: Start an Admin Session to Teach a Workflow

As an operator, I want to open an admin/config session and tell the agent I want to teach it how to book a trip so that I can author an automation skill conversationally.

**Acceptance criteria**

- The operator can start a configuration session scoped to authoring a new skill/workflow ("how to book a trip").
- The agent confirms the goal and explains it will build a reusable skill plus the rules that activate it.
- The flow runs in the shared thread panel/config surface (consistency with 7.2 / US-QAE-01).

### US-SDA-02: Ingest a Training Document as the Source of Truth

As an operator, I want to paste in / upload the PDF I use to train new travel agents so that the skill is grounded in our actual booking procedure.

**Acceptance criteria**

- The config session accepts an uploaded/pasted document (e.g. PDF) and extracts its content for the agent to read (reusing attachment extraction, 4.2).
- The extracted document is attached to the config context as a labeled, inspectable source artifact with provenance (which file, when, by whom).
- Ingestion is read-only and the document is handled under tenant data-isolation and the non-private boundary.

### US-SDA-03: Synthesize a Skill (Engineered Prompt) Activated on Classification

As the config agent, I want to turn the training document into a skill whose engineered prompt/instructions are injected when the agent determines travel needs to be booked so that the right guidance is present exactly when the workflow activates.

**Acceptance criteria**

- The agent synthesizes a skill from the document: name, description, activation triggers, instruction/prompt text, and the tool steps it expects to use (skill model per 4.6).
- The skill is bound to activate on classification/intent — i.e. when the agent identifies a "book travel" message, a rule activates the skill (`assign_skill` effect, 2.2) and its engineered prompt is injected as the `skill_instructions` layer (2.4).
- The synthesized skill is shown as an editable proposal (prompt text, triggers, tools) before anything is committed.
- The skill proposal carries provenance linking it back to the source document (US-SDA-02).

### US-SDA-04: Config Agent Detects Risky Actions and Requires Approval by Default

As the config agent, I want to recognize that booking travel is a consequential action and configure the relevant tools to require operator approval by default so that the automation can prepare bookings but never commit them unsupervised.

**Acceptance criteria**

- While designing the skill, the agent inspects the tools it will use and identifies which perform consequential/risky actions (irreversible, commits funds, makes external commitments such as a booking), using both declared tool metadata (`side_effects`, category) and reasoning about consequence — not metadata alone.
- For those tools, the agent proposes an **approval-required default** (via `require_approval` / per-tool approval policy, 2.2 / US7-ARC-08), with a recorded rationale (e.g. "booking commits funds and is hard to reverse").
- The default is safety-biased: when consequence is uncertain, the agent gates rather than auto-approves; the operator can review and adjust per tool before commit.
- The gating is committed as part of the skill bundle so that, at runtime, those tool calls are blocked for approval regardless of automation mode unless explicitly overridden.

### US-SDA-05: Practice, Then Commit the Skill Bundle

As an operator, I want to validate and commit the skill (prompt + activation rule + approval gating) as one unit so that future booking requests are handled consistently and safely.

**Acceptance criteria**

- The draft skill bundle can be practiced against a representative message before commit (reuse US-QAF-04 practice harness; bookings are stubbed/side-effect-free in practice).
- Commit applies the skill, its activation rule, and its approval-gating atomically with shared provenance and joint rollback (reuse US-QAF-05).
- The committed approval defaults are auditable and attributable.

---

## Epic B — Run: Classify, Activate Skill, Attempt Booking

### US-SDA-06: Activate the Skill and Inject Its Prompt on a Matching Message

As the automation agent, I want an incoming "please book it" message to activate the booking skill and load its engineered prompt so that I follow the operator's procedure.

**Acceptance criteria**

- A later customer message asking to book the travel is classified / triggers skill activation (forced classification, 4.5; `assign_skill`, 2.2).
- The skill's engineered prompt is injected as the `skill_instructions` layer for that run (2.4), visible/inspectable as the reason the agent is following this procedure.
- Skill activation is recorded as an inspectable event in the timeline.

### US-SDA-07: Make Booking Tool Calls, Gated by Approval

As the automation agent, I want to make the multiple tool calls needed to book travel, with the consequential ones held for approval, so that work is prepared but commitments wait for the operator.

**Acceptance criteria**

- The agent issues the multiple tool calls the booking procedure requires; non-consequential lookups run normally.
- Tool calls flagged approval-required (from US-SDA-04) are blocked pending approval and emit approval requests rather than executing (2.3 approval flow), each with a human-readable description of what will happen.
- The run checkpoints/pauses cleanly while awaiting approval and leaves the conversation in a known-good state (2.3).

---

## Epic C — Review and Approve

### US-SDA-08: Operator Reviews and Approves the Booking Tool Calls

As an operator, I want to open the conversation later, double-check what the agent did, and approve the tool calls so that the travel is booked only after my review.

**Acceptance criteria**

- The operator opens the thread and sees the full timeline: classification, skill activation, the lookups, and the pending approval-gated booking calls (rendered as approval widgets, 6.1).
- The operator can inspect each pending tool call's arguments and the surrounding conversation before deciding, and can approve, deny, or modify (spec §8; 6.1).
- On approval, the gated tool calls execute and complete the booking; the outcomes and the approval decisions are recorded in the timeline/audit.
- Denied/modified calls let the agent adapt rather than failing the run (2.3).

---

## Net-New Functional Requirements

Only the genuinely new capabilities are listed; shared design-time and runtime capabilities are cross-referenced. Gap status uses the same Covered / Extend / Net-new convention as the QAF file.

| Capability | Status | Story / where |
|------------|--------|----------------|
| Ingest a document into a config session and extract its content | **Extend** | US-SDA-F01 (attachment extraction = 4.2; ingestion-as-config-input is new) |
| Synthesize a skill (engineered prompt + activation rule) from a source | **Net-new** | US-SDA-F02 (skill model = 4.6; `assign_skill` = 2.2; synthesis-from-source is new) |
| Config agent **detects consequential tool actions** and sets approval-required by default | **Net-new** | US-SDA-F03 — the key capability |
| Classify/activate skill + inject `skill_instructions` at runtime | **Covered** | tasks/phase2/2.2 (`assign_skill`), tasks/phase2/2.4, tasks/phase4/4.5 |
| Block consequential tool calls for approval; review/approve in-thread | **Covered** | tasks/phase2/2.3 (approval flow), tasks/phase6/6.1, US7-ARC-08, spec §8 |
| Practice + atomic commit + joint rollback of the bundle | **Covered (reuse)** | US-QAF-04, US-QAF-05 |

### US-SDA-F01: Document Ingestion as a Configuration Input

As the config agent, I want to ingest a document into a configuration session and read its content so that authored skills/prompts can be grounded in the operator's existing material.

**Acceptance criteria**

- A config-scoped path accepts an uploaded/pasted document and extracts text/structure (reusing attachment extraction tooling, 4.2), attaching it as a labeled, inspectable source artifact with provenance.
- Multiple document types are supported at least via the existing extraction stack (PDF first); unsupported types fail with a clear message.
- Ingested content is read-only, scoped to the config session, and handled under tenant isolation.

*Enables US-SDA-02. Extends tasks/phase4/4.2 (extraction exists; ingestion-as-config-input is the new surface). Sibling of US-QAF-01 (which ingests a conversation).*

### US-SDA-F02: Synthesize a Skill and Its Activation Rule from a Source

As the config agent, I want to turn an ingested source (document or conversation) into a skill — engineered prompt, triggers, and tool steps — plus the rule that activates it, so that operator know-how becomes a reusable, context-activated behavior.

**Acceptance criteria**

- The agent produces a skill proposal (name, description, instruction/prompt text, expected tool steps) conforming to the skill model (4.6), shown as an editable draft before commit.
- The proposal includes the activation binding: a rule that activates the skill on the relevant classification/intent (`assign_skill`, 2.2) and injects the prompt as the `skill_instructions` layer (2.4).
- The skill + activation rule are committed as part of an atomic bundle (US-QAF-05) with provenance back to the source.

*Enables US-SDA-03. Net-new synthesis step; builds on tasks/phase4/4.6, tasks/phase2/2.2, tasks/phase2/2.4. Composes with the change-set/commit flow (US-QAF-03/05).*

### US-SDA-F03: Detect Consequential Tool Actions and Gate Them by Default

As the config agent, I want to identify which tool calls in a workflow perform risky/consequential actions and set them to require operator approval by default so that automations prepare consequential work but never commit it unsupervised.

**Acceptance criteria**

- During design, the agent evaluates each tool the workflow will use for consequence — combining declared metadata (`side_effects`, category, `requires_approval` default from registering-functionality.md) **with reasoning** about irreversibility, financial commitment, and external commitments (e.g. bookings, sends, deletions).
- For tools judged consequential, the agent proposes an approval-required default expressed through the existing approval-policy mechanism (`require_approval` effect / per-tool policy, 2.2; consistency with US7-ARC-08), each with a recorded rationale.
- The behavior is safety-biased: when consequence is uncertain, gate; the operator can review and override per tool before commit, and overrides are audited.
- Committed gating causes those tool calls to be blocked for approval at runtime regardless of automation mode unless explicitly overridden, and records that the approval requirement came from this design-time decision (consistency with US7-ARC-08 attribution).

*Enables US-SDA-04 and US-SDA-07. Net-new: existing approval defaults are static (metadata-driven) or rule-driven; this is the config agent **reasoning about risk during design** and proposing gates. Builds on tasks/phase2/2.2 (`require_approval`), tasks/phase2/2.3 (approval flow), docs/registering-functionality.md, spec §8.*
