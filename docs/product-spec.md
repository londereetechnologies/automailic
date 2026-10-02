# Automailic Product Overview and Requirements

## Purpose

Automailic is an agentic email workspace that combines an email client or plugin with a Copilot-style conversational interface. The system treats each email thread as a first-class AI workstream. For every email conversation, Automailic can create a parallel agent conversation that accumulates context, reasons over the thread, proposes actions, and collaborates with the user on execution.

The goal is not only to assist with drafting replies, but to automate the operational work around email: scheduling meetings, updating calendars, gathering account information, generating quotes, preparing responses, and coordinating tool-driven workflows before the user manually intervenes.

The intended adoption model is progressive rather than all-or-nothing. Users should be able to start with a copilot-style assistant, then gradually refine prompts, tools, skills, rules, and approval policies until specific categories of work are reliable enough to automate selectively without surrendering meaningful control.

## Product Vision

Automailic should behave like an always-available operations copilot for email:

- The platform must support multiple tenants and multiple email clients from the start.
- Every email thread can have a dedicated AI conversation with persistent state.
- Automation can be off, suggested, or fully active per thread.
- The AI can proactively prepare work when new mail arrives.
- The user remains in control of sensitive actions through explicit approvals, policy settings, and auditability.
- The full lifecycle of reasoning, tool usage, approvals, and responses is visible in an interactive side panel tied to the email thread.
- The product should let users move gradually from assistive behavior to curated autonomy by refining prompts, tools, and rules over time.

## Foundational Design Principles

### Multi-Tenant and Cross-Client by Default

The system must be designed as a multi-tenant platform rather than a single-organization tool. It must also avoid coupling conversation identity or behavior to a single email client's proprietary thread model.

Cross-client support should be based on open email standards wherever possible:

- Message identity should key off the RFC-style `Message-ID` header.
- Conversation grouping should be derived from `In-Reply-To` relationships rather than client-specific conversation APIs.
- Client-specific identifiers may be stored as secondary references, but must not be the canonical thread identity.

### Pluggable Infrastructure

Persistence and client integration must be abstracted behind interfaces so adopters can swap implementations without changing the core orchestration model.

This includes at minimum:

- Email client adapters.
- Persistence drivers.
- Tool and skill registries.
- MCP server integrations.
- Rendering and message-normalization components.

### Configurable Agent Behavior

Agent behavior must be policy- and context-driven rather than hardcoded.

Prompt selection, tool stacks, handoff logic, forced tool calls, pre-start hooks, and automation policies should all be determined by a rules engine that can classify a message or thread and attach the appropriate behavior profile.

That rules engine is the core control surface for progressive automation. It should let users and administrators decide when messages run automatically, which actions require approval, when approvals may be skipped, whether the agent may send messages on the user's behalf, and what level of autonomy is acceptable for different message categories.

### Progressive Autonomy with Human Control

Automailic should support a deliberate progression from observation to execution:

- First, the agent explains and prepares work without taking action.
- Next, the agent performs low-risk lookups and draft generation while routing consequential actions for approval.
- Finally, the user may mark narrow, well-understood workflows as autonomous through rules, while still preserving visibility, auditability, and override controls.

The system should make it easy to increase automation in small increments and equally easy to pull automation back when confidence or policy changes.

## Core Concept

### Parallel Agent Conversation Per Email Thread

Each email thread has an associated agent conversation. This conversation is separate from the human-visible email thread, but linked to it.

The agent conversation stores:

- A system prompt defining role, policies, tools, and behavioral constraints.
- Email arrivals transformed into structured user turns.
- Explicit user chat messages entered in the plugin UI.
- Agent responses shown in the panel.
- Tool calls and tool results.
- Reasoning checkpoints or summaries that preserve why the agent chose a plan.
- Approval requests and approval outcomes.
- Draft artifacts such as reply candidates, quotes, summaries, or meeting proposals.

This makes each email thread behave like a durable task-oriented workspace rather than a stateless prompt.

### Canonical Message and Conversation Identity

The system should use open header-based identity rules as the canonical source of message and thread grouping:

- Each email message is keyed by its normalized `Message-ID` header.
- When the system first sees a message whose parent is unknown, that message initializes a new conversation and its internal computed `Conversation-ID` is set to its own `Message-ID`.
- When the system sees a message with an `In-Reply-To` header referencing a known message, the new message adopts the existing internal computed `Conversation-ID` of the referenced message.
- Client-native thread identifiers may be stored for lookup and synchronization, but canonical conversation grouping should remain based on these open rules.

This model is intentionally simple, portable, and deterministic across clients.

### Singleton Agent Per Conversation

Each conversation should have one primary live agent execution context at a time.

- New events must be merged into the persistent conversation state.
- Concurrent arrivals should enqueue or coalesce work for the same conversation rather than spawning multiple parallel primary agents.
- Subagents may be spawned by the primary agent for bounded specialist tasks, but these remain children of the primary conversation execution.
- Outside of explicit subagent workflows, the system should never run more than one primary agent for the same conversation at once.

### Automation Modes

Automailic should support at least three modes per email thread:

1. Manual
   The agent conversation exists only when the user opens the panel or explicitly starts it.
2. Assisted
   New mail may trigger lightweight analysis and preparation, but external actions and reply drafts remain gated behind user review.
3. Automated
   New mail automatically starts or continues the agent conversation. The agent can proactively analyze the email, invoke tools, prepare artifacts, request approvals, and potentially send replies if policy allows.

Automation mode may be determined by:

- Global user preferences.
- Mailbox or folder rules.
- Sender or domain trust level.
- Thread classification.
- User overrides on a specific thread.

## User Experience Overview

### Entry Points

Users should be able to engage Automailic through multiple entry points:

- Viewing an email and opening the thread-side AI panel.
- Clicking a button to start the AI conversation for a thread.
- Receiving proactive suggestions when a new email arrives.
- Enabling automation for a sender, thread, folder, or category.

### Thread Panel

The primary UI surface is a thread-scoped side panel that shows:

- The current status of the agent conversation.
- A chat-style timeline of projected conversation turns.
- Structured summaries of recent emails in the thread.
- Pending action requests requiring approval.
- Draft replies or generated artifacts.
- A log of tool calls and their results.
- A mode indicator showing whether automation is manual, assisted, or automated.

The panel should function like a standard chat interface for text turns, while rendering non-text or structured events as specialized widgets within the same timeline.

Examples include:

- An email-arrived event rendered as a compact message widget showing key message details.
- A tool-call event rendered as a widget showing what tool was requested, its arguments, execution status, and any approval controls.
- A draft-reply event rendered as a draft widget that can be reviewed, copied, edited, approved, or sent depending on policy.
- An approval request rendered as an action widget with explicit approve, deny, or modify controls.

Event widgets should allow inspection of the underlying artifact rather than only displaying flattened text. For example, clicking an email widget should open a richer message view and, when supported by the client integration, navigate the host email client to that specific message.

The panel should let the user:

- Send instructions to the agent.
- Approve or deny proposed actions.
- Edit drafts before sending.
- Copy drafts when the system is not permitted to send on the user's behalf.
- Toggle automation settings.
- Inspect why the agent took a step.
- Resume a paused workflow.
- Inspect event details, including underlying emails, tool requests, tool outputs, and artifacts.

### Example Flows

#### Meeting Proposal

An incoming email proposes a meeting time.

- The email is recorded as a user turn in the thread's agent conversation.
- The agent extracts candidate dates, attendees, and intent.
- The agent checks calendar availability.
- The agent prepares one or more calendar actions.
- The user is asked to approve creating or updating the calendar event.
- The agent drafts a confirmation reply.
- If allowed, the user sends the reply or the system sends it automatically.

#### Rescheduling

An email suggests a new time for an existing meeting.

- The agent recognizes the related event.
- The agent proposes an event update.
- The user approves or rejects the update.
- The agent prepares the reply communicating acceptance or alternative options.

#### Quote Request

A customer asks for pricing.

- The agent classifies the request and extracts needed details.
- The agent pulls product, pricing, or CRM context.
- The agent generates a quote draft or formal quote artifact.
- The user reviews pricing and approves sending.
- The agent prepares the reply with the quote attached or embedded.

## Functional Requirements

### 1. Email Thread Modeling

- The system must support multi-tenant storage and processing boundaries.
- The system must support multiple email clients through a common abstraction layer.
- The system must map incoming and outgoing messages into durable email threads.
- The system must associate exactly one primary agent conversation with each email thread.
- The system must support resuming a prior agent conversation when new messages arrive in the same thread.
- The system must preserve message metadata including sender, recipients, timestamps, subject, message IDs, attachments, and quoted text.
- The system must store a normalized representation of email content for downstream agent processing.
- The canonical message key must be the normalized `Message-ID` header.
- The canonical conversation grouping mechanism must derive `Conversation-ID` from the first seen message and `In-Reply-To` relationships.
- The system must support storing client-native message and thread identifiers as non-canonical secondary metadata.
- The system must tolerate out-of-order arrival, duplicate delivery, and delayed discovery of parent messages.

### 2. Email Content Representation

- The system must support rendering email bodies for agent consumption in at least three formats:
   - Simplified HTML preserving structural tags with minimal or no styling.
   - Markdown for text-oriented processing.
   - Rendered image output for layout-sensitive content.
- The system must provide a mechanism to choose or negotiate the representation format per message, per agent, or per rule.
- The system must support trimming messages to their exclusive contribution, excluding quoted prior thread content when possible.
- The platform must provide a built-in quoted-content trimming capability.
- The email client adapter interface must allow a client-specific implementation to provide a more accurate exclusive-content extraction when supported.
- Major inline images should be able to remain associated with their corresponding image tags as inline image items when configured.
- Attachments, headers, message fields, and normalized body variants must be addressable as discrete inspectable objects.

### 3. Agent Conversation Model

- Each thread conversation must persist ordered turns and events.
- The conversation must support multiple event types, including email turns, user chat turns, agent messages, tool calls, tool results, approval requests, approval decisions, and system checkpoints.
- Persisted conversation state must treat these as native event artifacts rather than only as flattened chat turns.
- The system must support projecting native events into agent-visible `system`, `user`, `assistant`, and `tool` turns when building model context.
- The system must support projecting the same native events into richer UI-specific renderings so that, for example, an email-received event is displayed differently from a manual user chat message.
- The conversation must support incremental context loading so long-running threads remain usable.
- The system must preserve enough structured state to reconstruct the agent's working history for audit and debugging.
- The conversation must be able to integrate new email events over time without losing continuity.
- The conversation model must support representing the email thread as an inspectable resource tree or filesystem-like surface for the agent.

### 4. Agent Execution Semantics

- The system must enforce singleton execution for the primary agent on a conversation.
- The system must persist execution state so processing can resume after crashes, reloads, or handoff between workers.
- The system must support event-driven wake-up when new messages or approvals arrive.
- The system must support subagent execution while preserving a single primary conversation owner.
- The system must prevent duplicate primary runs caused by concurrent event delivery.

### 5. Automation Lifecycle

- The system must support starting a conversation automatically when a new email arrives, based on policy.
- The system must support manual start by the user from the thread UI.
- The system must support pausing, resuming, and disabling automation per thread.
- The system must support escalation from manual to assisted or automated modes.
- The system must support user-defined and admin-defined policies that gate automation behavior.
- The automation lifecycle must support gradual enablement, allowing a user to promote only specific message classes or workflows to higher autonomy.

### 6. AI Processing

- The system must convert incoming email messages into structured prompts or turns for the agent.
- The agent must be able to summarize thread context and identify tasks, intents, deadlines, entities, and required follow-up.
- The agent must be able to generate drafts, summaries, checklists, extracted action items, and proposed workflows.
- The agent must be able to maintain thread-local memory and state across multiple emails.
- The agent must be able to emit reasoning checkpoints or compact plan summaries that explain major decisions.
- The agent runtime must support context-dependent prompting based on rules, classifications, and tenant configuration.
- The system must support forced pre-agent hooks that execute before the first model turn for a message when configured.
- Pre-agent hooks must be able to enrich the thread with context such as customer, organization, or account matches.

### 7. Tool Use, Skills, and MCP Integration

- The agent must be able to call tools relevant to email workflows.
- The platform must make it easy for adopters to register custom skills, tools, and MCP servers from their existing agent stack.
- Tool and skill availability must be configurable per tenant, per rule, per conversation class, or per agent profile.
- Initial tool categories should include:
   - Email inspection tools for headers, attachments, quoted segments, and message metadata.
   - Message-body inspection tools for simplified HTML, markdown, rendered-image views, and exclusive-content views.
   - Calendar tools for lookup, scheduling, rescheduling, and attendee management.
   - Contact and CRM lookup tools.
   - Document and quote generation tools.
   - Search and retrieval tools across internal systems.
   - Drafting and send-mail tools.
- Filesystem-like conversation tools that let the agent inspect and manipulate message-scoped resources.
- Tool calls must be logged in the thread conversation.
- Tool results must be visible to the user in an inspectable format.
- The system must support policy-based gating for tool execution.
- The system must allow skills or tools to inspect individual emails, fields, attachments, rendered media, and derived artifacts.

### 8. Approval Workflow

- The system must distinguish between informational tool usage and consequential actions.
- Consequential actions must create explicit approval requests unless policy permits autonomous execution.
- Approval requests must include a human-readable explanation of what will happen and why.
- The user must be able to approve, deny, or modify the proposed action.
- Approval decisions must be recorded in the thread conversation.
- Denied actions must allow the agent to revise its plan.
- Approval policy must be configurable by rules for both tool usage and message sending behavior.
- The system must support per-action and per-tool approval requirements rather than only conversation-wide approval modes.
- The system must support explicit control over whether the agent may send messages on the user's behalf, and under what conditions.

### 9. Drafting and Replying

- The system must generate reply drafts based on thread context and tool outputs.
- The system must support multiple candidate drafts when uncertainty or tone choice is relevant.
- The user must be able to edit a draft before sending.
- The system must support send-on-approval workflows.
- Automated sending must be configurable and limited by policy, trust level, and user preference.
- The system must make sent, proposed, and blocked outbound messages fully auditable inside the conversation timeline.

### 10. Rules and Behavior Assignment

- The system must include a rules engine that maps message, sender, mailbox, tenant, and conversation context to agent behavior.
- Rules must be able to choose prompts, tools, skills, MCP servers, handoff targets, automation mode, and approval posture.
- Rules must be able to trigger forced tool calls or pre-start hooks before agent execution begins.
- Rules should support matching on tenant, mailbox, sender, domain, recipients, folder, labels, extracted entities, and external lookup results.
- Rules should be able to distinguish contexts such as known customers, unknown external senders, and internal organizational traffic.
- Rules must be able to decide whether a message run starts automatically or waits for manual initiation.
- Rules must be able to decide which tools are always allowed, always blocked, or approval-gated.
- Rules must be able to decide whether outbound email may be drafted only, proposed for approval, or sent autonomously.
- Rules should support iterative refinement so users can gradually tighten prompts, tools, and autonomy boundaries based on observed behavior.

### 11. Integration and Driver Interfaces

- The system must define a pluggable email client driver interface for fetching messages, rendering content, extracting exclusive content, enumerating attachments, and performing email actions.
- The system must define a pluggable persistence driver interface for storing conversations, messages, events, approvals, artifacts, locks, and execution state.
- Driver interfaces must be stable enough that alternative implementations can be swapped without changing core orchestration logic.
- Client drivers must be able to expose optional native capabilities while preserving the canonical portable model.

### 12. User Interface

- The system must provide a thread-level panel embedded in or adjacent to the email client.
- The panel must show the current conversation status and latest actions.
- The panel must render a mixed timeline of emails, agent messages, tool calls, and approval events.
- The panel must surface pending approvals prominently.
- The panel must support composing instructions to the agent in natural language.
- The panel must provide clear affordances for enabling or disabling automation.
- The panel must make it easy to understand what the agent did, when it did it, why it did it, and what remains blocked on human review.
- The panel should support controls that let users refine rules or autonomy posture based on what happened in the current thread.

### 13. Observability and Auditability

- The system must maintain an auditable event log for each thread conversation.
- The system must make it possible to inspect what inputs, tools, and approvals led to a sent reply or action.
- The system must record policy decisions that blocked or allowed automation.
- The system must support operator diagnostics for failed tool calls, agent errors, or policy denials.
- The system must record rule matches, pre-start hooks, and execution-lock decisions for debugging.
- The thread view and conversation timeline are intended to be the same primary surface: both the day-to-day user interface and the auditable event log.
- That shared thread view must allow users to review what the agent did, when, and why in conversational form while also serving as the place where they inspect artifacts, approve actions, and collaborate with the agent.

## Non-Functional Requirements

### Security and Privacy

- The system must treat email content and generated artifacts as sensitive data.
- Tenant data must be logically isolated and access-controlled.
- Data access must honor mailbox permissions and enterprise access rules.
- Tool access must be scoped to the minimum permissions needed.
- Sensitive actions must require explicit authorization unless clearly covered by policy.
- The system should support redaction or masking for especially sensitive fields.

### Reliability

- Conversations must survive client refreshes, reconnects, and transient backend failures.
- The system should tolerate duplicate email delivery and repeated webhook events.
- The system should tolerate out-of-order email discovery relative to parent messages.
- Tool actions should be idempotent where feasible.
- The system should support retries with clear failure visibility.
- The primary-agent singleton guarantee must be enforced with durable locking or equivalent coordination.

### Performance

- Thread context loading should feel near-interactive for active conversations.
- New-email automation should begin quickly enough to feel proactive.
- The UI should stream progress for multi-step workflows instead of appearing stalled.

### Scalability

- The system must support many concurrent thread conversations across users, tenants, mailboxes, and clients.
- Long-lived conversations must be summarized or compacted without losing key audit history.
- Tool execution infrastructure must support parallelism with policy-aware rate limiting.

### Extensibility

- The system should support adding new email client drivers and persistence drivers without redesigning core orchestration.
- The system should support adding new tool types without redesigning the conversation model.
- The system should support adding tenant-specific skill packs, tool registries, and MCP integrations.
- The conversation/event schema should support future event types.
- The policy engine should support additional decision criteria over time.

## Suggested System Components

This is an initial conceptual decomposition, not a final architecture.

### Client Integration Layer

- Email plugin or extension surfaces across multiple clients.
- Thread panel UI.
- Controls for automation mode, approvals, and draft review.
- Client adapter interface for normalized message and action access.

### Message Normalization and Rendering Layer

- Normalizes headers, participants, and message structure.
- Computes canonical `Message-ID` and `Conversation-ID` mappings.
- Produces simplified HTML, markdown, rendered-image, and exclusive-content variants.
- Tracks inline media relationships.

### Thread Conversation Service

- Stores thread-linked conversations.
- Persists event timeline.
- Provides APIs for loading and appending events.
- Maintains durable conversation identity across clients.

### Automation Orchestrator

- Listens for email events.
- Resolves applicable automation policies.
- Starts or resumes thread agent runs.
- Tracks in-flight workflows.
- Enforces singleton execution for the primary agent.

### Agent Runtime

- Builds prompts from thread state.
- Executes model turns.
- Emits checkpoints, tool requests, and responses.
- Produces structured outputs for downstream workflow logic.
- Supports skill, tool, and MCP composition.
- Supports controlled subagent spawning.

### Rules Engine

- Classifies messages and threads into behavior profiles.
- Selects prompts, tools, handoffs, automation mode, and pre-start hooks.
- Supports tenant-specific policy configuration.

### Policy and Approval Engine

- Decides which actions are allowed, blocked, or approval-gated.
- Evaluates user, admin, sender, and thread-level rules.
- Records approval outcomes.

### Tool Gateway

- Exposes internal and external tools to the agent.
- Normalizes tool execution and response schemas.
- Enforces auth, rate limits, and logging.
- Hosts pluggable skill and MCP integrations.

### Artifact Services

- Draft generation.
- Quote generation.
- Calendar event preparation.
- Attachment packaging.

### Persistence Abstraction Layer

- Provides swappable storage backends.
- Persists messages, conversations, events, locks, and artifacts.
- Supports multi-tenant partitioning.

## Data Model Outline

At a minimum, the system will likely need the following entities:

- User
- Tenant
- Mailbox
- ClientBinding
- EmailThread
- EmailMessage
- AgentConversation
- ConversationEvent
- ToolInvocation
- SkillBinding
- McpServerBinding
- ApprovalRequest
- ApprovalDecision
- DraftArtifact
- AutomationPolicy
- BehaviorProfile
- RuleDefinition
- MessageRenderVariant
- ConversationLock
- AgentRun

Each `ConversationEvent` should be typed and timestamped, and should include enough metadata to reconstruct UI state and backend behavior.

`ConversationEvent` should be the canonical persisted representation, while agent chat turns and UI timeline entries should be treated as derived projections over that underlying event stream.

`EmailMessage` should store canonical header-derived identity, secondary client-specific identifiers, render variants, attachment metadata, and parent linkage.

## Open Product Decisions

These questions should be resolved before implementation begins:

1. What is the first host environment: Outlook add-in, Gmail extension, standalone client, or something else?
2. What degree of visible reasoning should be exposed to end users versus internal debug surfaces?
3. Which actions, if any, may execute fully autonomously in v1?
4. Which enterprise systems are in scope for initial integrations: calendar, CRM, quoting, ticketing, knowledge base?
5. What specific rule syntax or configuration model should be used for behavior assignment?
6. What retention policy applies to email-derived AI conversation data?
7. How should trust and automation defaults be configured for new senders or unknown domains?
8. Which persistence drivers should be supported first?
9. Which email client drivers should be implemented first while preserving cross-client portability?
10. How much filesystem-like manipulation should the agent have over message-scoped resources?

## Proposed v1 Scope

An initial version should stay narrow and prove the core model.

### In Scope for v1

- Cross-client core abstractions even if only a small number of client drivers ship initially.
- Multi-tenant-aware core storage and orchestration.
- Thread-scoped AI panel.
- Durable agent conversation per email thread.
- Canonical header-based message and conversation identity.
- Manual and assisted automation modes.
- Structured event log.
- Rules-driven prompt and tool selection.
- Pluggable persistence and email client driver interfaces.
- Approval workflow for consequential actions.
- Calendar scheduling and rescheduling use cases.
- Reply draft generation.
- Basic quote-generation workflow if pricing data is accessible.

### Out of Scope for v1

- Fully autonomous sending for all message types.
- Broad multi-system enterprise orchestration.
- Multi-agent swarms across one thread.
- Deep analytics or managerial reporting.
- Complex admin governance UI beyond essential policy controls.

## Acceptance Criteria for the Specification Phase

Before implementation starts, the project should exit the specification phase with:

- Agreement on the primary user persona and first deployment context.
- Agreement on v1 scope and non-goals.
- A first-pass architecture decision on client integration and backend hosting.
- A typed conversation/event model draft.
- A canonical message and conversation identity specification.
- A driver interface draft for persistence and email clients.
- A rules-engine configuration draft for prompt, tool, and handoff selection.
- A tool inventory with approval classification.
- A security and data-handling review for email content and generated actions.

## Next Recommended Documents

After this overview, the next specification documents should likely be:

1. Product requirements document for the v1 use cases.
2. Conversation and event schema specification.
3. Canonical message identity and conversation grouping specification.
4. Driver interface specification for persistence and email clients.
5. Policy, rules, and approval model specification.
6. System architecture and service boundaries.
7. UI flows and thread panel interaction design.
8. Integration contracts for email, calendar, and quote-generation systems.