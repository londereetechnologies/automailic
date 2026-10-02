# Quote Automation End-to-End Story

**Primary phase alignment:** 7.2, 7.3, 7.4 (configuration agents & surfaces), 2.2 (rules engine), 2.3 (agent runtime), 2.4 (prompt assembly)
**Secondary phase alignment:** 4.3 (interactive media tools), 4.4 (email action tools), 4.5 (forced automation tools), 4.6 (tool registration), 6.1 (thread panel), 6.2 (mail UI), 6.4 (gmail plugin)
**Related tasks:** tasks/phase7/7.2-configuration-agents.md, tasks/phase7/7.3-cli.md, tasks/phase7/7.4-served-config-ui.md, tasks/phase2/2.2-rules-engine.md, tasks/phase2/2.3-agent-runtime.md, tasks/phase2/2.4-prompt-assembly.md, tasks/phase4/4.3-interactive-media-tools.md, tasks/phase4/4.4-email-action-tools.md, tasks/phase4/4.5-forced-automation-tools.md, tasks/phase4/4.6-tool-registration.md, tasks/phase6/6.1-thread-panel.md, tasks/phase6/6.2-mail-ui.md, tasks/phase6/6.4-gmail-plugin.md
**Related stories:** tasks/user-stories/ad-hoc-rules-configuration.md (US7-ARC-01, -03, -04, -05, -07, -08, -09)

This is a single end-to-end scenario told from the perspective of one operator, decomposed into stories that span configuration, execution, and refinement. It is deliberately cross-phase: the value is in the loop from *teaching* an automation by example, to *watching it run* on real mail, to *correcting it in place*, to *committing the lesson back* into rules and prompts. Where a step is already covered by the rules-config stories it cross-references them rather than restating them.

## Persona and Background

The operator is a **non-technical owner of a small travel agency**. Inbound mail is high-volume and varied: quote requests, vacation-planning back-and-forth, travel advice, bookings/engagements, itinerary coordination, traveler notifications, and machine/partner messages from airlines, hotels, and resorts (updates, issues, deals), plus internal traffic. The agency already runs a basic internal agentic chatbot that handles small tasks but cannot automate this work end to end. The owner wants to automate **non-private** communications **without losing the "human touch."**

## Scope and Assumptions

- Preconfig/bootstrap, persistence, email-provider (Gmail) integration, SSO consent, and shared-service org setup are **out of scope here** and covered by setup stories (see tasks/phase7/7.1-setup-agent.md and docs/setup-ux.md).
- The deployment is a **shared/org-wide service**: automation conversations are shared across the organization. Anyone who can see a given `Message-ID` sees the same agent/automation conversation for it.
- The operator has access to a **config/admin agent surface** and can open the **plugin UI inside the org's Gmail client**.
- This story begins at **automation design** and ends at **in-thread refinement**.
- **Domain tools are integrated, not built.** Sourcing (flights/stays), CRM/booking lookup, and quote/document generation come from the operator's existing or integrated tools (MCP / custom / agent-generated) — Automailic owns email, chat-driven automation, orchestration, artifacts, approvals, and audit, not the domain logic. See the Scope Boundary in tasks/user-stories/quote-automation-functional-requirements.md.

---

## Epic A — Design Quote Automation by Example

The operator teaches the system how to automate quotes by walking the config/admin agent through one real example, then having the agent *practice* until it reproduces the desired result.

### US-QAE-01: Be Prompted to Start Automating a Workflow

As an operator opening the setup/admin chat after basic setup, I want the agent to invite me to start automating a category of email so that I have an obvious entry point into building automations.

**Acceptance criteria**

- On opening the admin/config thread post-setup, the agent proposes starting an automation and surfaces candidate workflows to automate.
- The operator can express the target workflow in plain language (e.g. "automate my quotes") and the agent confirms scope before proceeding.
- The flow runs inside the shared thread panel/config surface, not a separate bespoke wizard (consistent with 7.2 / 7.4).

### US-QAE-02: Teach an Automation from a Real Example Conversation

As an operator, I want to point the agent at an existing real conversation as the worked example so that the automation is grounded in how I actually handle this work.

**Acceptance criteria**

- The operator can identify an example by asking the agent to find an existing request-for-quote conversation, by pasting a subject, or by otherwise referencing a message.
- The agent loads **all messages in that conversation** via a tool call and adds them to working context, visible as a tool-call event in the timeline.
- The selected example is recorded with provenance so later refinements can refer back to it.

### US-QAE-03: Capture the Operator's Manual Process as Structured Requirements

As an operator, I want to describe my real quoting process in my own words and have the agent turn it into structured automation requirements so that my tacit workflow becomes explicit configuration.

**Acceptance criteria**

- The agent elicits and captures, at minimum:
  - **Who am I talking to** — is this a returning customer, and where that history lives (prior bookings/customer record lookup).
  - **Trip type/intent** — what kind of vacation is being requested.
  - **Sourcing** — which services/tools are used to shop flights, stays, and prices.
  - **Itinerary planning** — how an itinerary is assembled for the customer.
  - **Preference discovery** — what questions are asked about the traveler's preferences.
  - **Known-customer context** — what is already known from previous bookings and where to find it.
  - **Quote production** — which tool(s) generate the professional-looking quote document.
- The agent captures the **classification/routing rule** the operator wants for quotes — e.g. send to a specific DL, sort into a specific folder/label, or simply tag/classify as a quote.
- Captured requirements are shown back to the operator as an editable structured summary before anything is committed.

### US-QAE-04: Have the Agent Plan the Configuration Changes Needed

As an operator, I want the agent to translate my requirements into a concrete plan of rules-engine, tool, prompt, and skill changes so that I can see *how* the automation will be built before it is built.

**Acceptance criteria**

- The agent produces a plan that maps captured requirements onto specific changes across the rules engine, tool stack/registration, prompts/overlays, and skills.
- The plan distinguishes the **forced classification/routing** behavior (e.g. classify-as-quote → move to "quotes" folder) from the **prepared-work** behavior (sourcing + quote assembly).
- The plan is presented as a draft/proposal and does **not** mutate live configuration until approved (cross-ref US7-ARC-01, US7-ARC-05).

### US-QAE-05: Practice the Automation by Simulation Before Committing

As an operator, I want the agent to "practice" the automation against the example and iterate until the result is right so that I trust it before it touches real incoming mail.

**Acceptance criteria**

- The agent simulates the new prompt + rules against the example conversation (dry-run / sample-message test, per 7.2 prompt-crafting and US7-ARC-05).
- The agent observes the simulated output, compares it to the desired result, and iterates on prompt/rules without committing.
- Each practice iteration is inspectable: the operator can see what changed between attempts and why.
- The operator reaches an explicit "this is what I want" state before commit.

### US-QAE-06: Commit the Automation So Future Matching Mail Is Handled

As an operator, I want the validated rules and features committed to the rules engine so that future messages meeting the criteria are automated the same way.

**Acceptance criteria**

- On approval, the rules, prompt revisions, tool/skill bindings, and classification/routing effect are committed atomically through the shared `RuleDefinition` contract.
- The commit records actor identity, the originating example, and rationale for audit/replay (cross-ref US7-ARC-04 provenance).
- Future inbound messages matching the criteria trigger the automation, including any `message_received` start behavior chosen for it (cross-ref US7-ARC-07).
- The operator can later roll back to the prior known-good configuration (cross-ref US7-ARC-05).

---

## Epic B — Inspect a Live Automated Quote Thread

The operator opens a real customer quote conversation and reviews everything the automation did, in the thread panel that doubles as the audit log.

### US-QAE-07: See the Full Automated Quote Timeline in the Thread Panel

As an operator viewing a customer-initiated quote conversation in the Gmail plugin, I want to see the complete, ordered record of what the automation did so that I can understand and trust the prepared quote.

**Acceptance criteria**

- The thread panel renders, in order:
  - The originating **email-received** event as a compact message widget.
  - A **reasoning chain** including a **forced tool call** that classified the message (e.g. as a quote), rendered as an inspectable tool-call widget (cross-ref US7-ARC-03, 4.5).
  - An **event showing the message was moved to the "quotes" folder/label** as a result of the routing rule.
  - A series of **tool-call events** showing the agent searching for flights and resort stays against criteria.
  - The **quote-assembly** work that turns those results into a quote document (4.3 media tooling).
- Each event is inspectable down to its underlying tool request/result or artifact, not just flattened text.
- The same timeline serves as both the working UI and the audit record (per spec §13).

### US-QAE-08: Inspect the Generated Quote Artifact and Its Inputs

As an operator, I want to open the generated quote document and trace which tool produced it and with what inputs so that I can spot mistakes in the prepared work.

**Acceptance criteria**

- The quote artifact is inspectable from the timeline (preview + underlying generation call).
- The operator can see which template and which tool inputs produced the document (e.g. that the "Disney" template was used).
- Discrepancies between the assembled quote and the actual sourced bookings are discoverable — e.g. the operator can tell that the "Disney" template was used even though no Disney property was actually booked.

---

## Epic C — Refine in the Thread, Then Debrief in Admin Mode

The operator corrects the specific output in the mail thread, then the agent switches to admin mode to fold the lesson back into the configuration.

### US-QAE-09: Correct the Output In-Thread by Talking to the Agent

As an operator, I want to fix a wrong artifact by chatting with the agent in the thread so that I get a result I'm happy with immediately, without leaving the conversation.

**Acceptance criteria**

- The operator can describe the problem in chat (e.g. wrong template for the actual booking) and the agent **re-runs/adjusts the document-generation tool call**.
- The corrected artifact is produced in-thread and the operator can confirm it is acceptable.
- The correction and the revised artifact are recorded in the timeline/audit history.

### US-QAE-10: Switch to Admin Mode for a Debrief — With Consent

As an operator, I want the agent to ask permission before switching from the mail thread into admin/configuration mode so that configuration changes only happen when I intend them to.

**Acceptance criteria**

- The agent **requests to switch to admin mode** to refine the prompt via a debrief; the switch happens only on operator acceptance.
- The mode switch is explicit and visible, distinguishing the mail-thread agent from the admin/config agent (per 7.2 governance boundaries).
- Admin-scoped configuration tooling becomes available only after the switch.

### US-QAE-11: Turn Debrief Feedback into Updated Rules and Prompts

As an operator, I want my debrief feedback to update the rules and prompts that drove this automation so that the same mistake is less likely next time and my new heuristics are captured.

**Acceptance criteria**

- In admin mode the agent **asks for feedback** and the operator explains heuristics that were not already encoded in the prompts (e.g. how to choose a template based on the actually-booked property).
- The agent edits the **specific rules-engine entries and prompt revisions relevant to this automation**, shown as editable proposals before commit (cross-ref US7-ARC-01).
- Committed changes carry provenance linking them to this conversation and debrief (cross-ref US7-ARC-04), are auditable, and are rollback-able (cross-ref US7-ARC-05).
- Only the prompts/rules relevant to this automation are touched; unrelated configuration is left unchanged.

---

## Cross-Cutting Acceptance Notes

- **Shared-service semantics:** every event, artifact, and configuration change in this story is visible to any org member who can see the underlying `Message-ID`, consistent with the org-wide shared deployment.
- **Human-in-the-loop:** consequential steps (committing config, switching to admin mode, sending any reply, high-impact tool calls) follow the approval-boundary model; nothing in this story implies fully autonomous send unless a rule explicitly grants it.
- **Auditability:** classification, folder routing, forced tools, sourcing tool calls, artifact generation, in-thread corrections, mode switches, and config commits are all recoverable from the timeline/audit log.
