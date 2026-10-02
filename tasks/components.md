# Components & Development Roadmap

## System Architecture Summary

Automailic is composed of layered components: a core engine, pluggable drivers, an agent runtime, a rules/configuration system, and multiple UI surfaces. The following is the complete set of components that must be developed, ordered by dependency (foundational components first).

## Cross-Cutting Frontend Constraints

- Default frontend stack: React for all major UI surfaces, with Tailwind CSS for shared styling primitives and density control.
- Shared UI strategy: one maintained thread-panel component and one shared design/token layer reused across the browser client and all plugin shells, rather than separate per-host UI implementations.
- Plugin-first density: plugin surfaces must assume constrained sidebars where horizontal space is scarce and vertical space is also limited.
- Layout rule: prefer flat composition, lightweight separators, compact rows, and tight padding over deeply nested cards, wide gutters, or heavy chrome.
- Browser mail UI may use wider layouts, but any component that also ships into Outlook, Gmail, Thunderbird, or similar hosts must still render cleanly in a dense 320-420px sidebar.

## UI Frame Model

- Four primary operator frames: a local CLI for quickstart and basic admin actions, a served config UI for setup and configuration once the backend is reachable, a plugin frame with live email context, and a lightweight browser mail client.
- Setup must exist in two forms: CLI quickstart before any server is running, and a served config UI after the app is up.
- The served config UI and plugin frame should converge on the same shared React + Tailwind thread-panel code path, with different host adapters and different context providers.
- The config UI removes email-message context and exposes administrative layers; the plugin frame keeps message context and switches conversations as the operator moves between emails.
- The mail client remains lightweight, but it also needs task- and classification-oriented navigation so the mailbox can act as a RAG-like working surface for the agent.

---

## Phase 1: Foundation

These components have no internal dependencies and must exist before anything else can run.

### 1.1 Event Store & Persistence Driver Interface

- Define the persistence driver interface (TypeScript/Python protocol)
- Implement SQLite reference driver (local mode)
- Implement Postgres reference driver (cloud mode)
- Event append with serializable ordering guarantees
- Conversation CRUD
- Lock primitives (acquire, renew, release with TTL)
- Tenant and user management
- Conformance test suite that validates any driver implementation

### 1.2 Event Schema & Types

- Define all event types as code (enums, payload dataclasses/models)
- Serialization/deserialization (JSON)
- Validation (ensure payloads match their declared type)
- Event envelope construction helpers (ID generation, timestamping, sequencing)

### 1.3 Identity Resolution

- Message-ID extraction and normalization
- Conversation-ID computation from In-Reply-To/References chains
- Fallback heuristics (subject matching, provider thread IDs)
- Orphan handling (provisional conversation assignment)
- Deduplication (same Message-ID arriving via multiple paths)

### 1.4 Email Server Driver Interface

- Define the email driver interface (connection, fetch, send, watch, poll)
- Credential injection from secrets store
- Capability declaration system
- Canonical identity mapping (provider IDs → Message-ID)
- Conformance test suite

---

## Phase 2: Core Engine

These depend on Phase 1 and form the operational backbone.

### 2.1 Conversation Manager

- Conversation creation flow (new email → identity resolution → record creation)
- State machine enforcement (created → active → paused → completed → archived)
- Inactivity rules (auto-pause, auto-complete, auto-archive)
- Participant tracking
- Multi-mailbox deduplication
- Conversation lookup by Message-ID, Conversation-ID, or search criteria

### 2.2 Rules Engine

- Rule storage and retrieval
- Match condition evaluation (all criteria types: sender, domain, label, intent, time, custom expressions)
- Effect application (prompt overlay, tool enable/disable, mode change, context injection, forced execution, automation start policy, tool approval override, tool input/config defaults)
- Conversation initialization policy evaluation (wait for user input vs. user view, message received, or explicit button)
- Priority-based conflict resolution
- Rule compilation for fast evaluation
- Dry-run and testing support
- Bulk create/import

### 2.3 Agent Runtime

- Pydantic AI integration (model interaction layer)
- Execution lifecycle: event → lock → context assembly → model turn → checkpoint → release
- Singleton enforcement (one agent run per conversation at a time)
- Agent wake-up trigger dispatch (new email, user view, user chat, button/manual start, approval resolved, scheduled, rule-forced)
- Rule-driven auto-start resolution for the first run on a conversation, including message-received initialization instead of waiting for first user input
- Checkpoint and recovery
- Token/cost tracking per run
- Model routing (provider selection, fallback chains)
- Execution mode support (local, cloud, hybrid)

### 2.4 Prompt Assembly Pipeline

- Base prompt loading (per-tenant, per-mailbox)
- Rule-driven overlay injection
- Skill instruction injection
- Context injection (from rules, from conversation history)
- Event-to-turn projection (converting event stream into model-consumable turns)
- Context window management (truncation, summarization for long conversations)

### 2.5 Tool Framework

- Tool registration and discovery
- Tool invocation lifecycle (start → execute → complete/fail)
- Approval gate integration (block tool calls that require approval, including rule-driven approval overrides)
- Side-effect declaration and tracking
- Rule-driven default argument and configuration overlay merge before tool execution
- Result capture and event emission
- Timeout and resource limits

---

## Phase 3: Email Drivers

Concrete implementations of the email server driver interface. Can be developed in parallel.

### 3.1 IMAP/SMTP Driver

- IMAP connection management (with IDLE for push)
- Message fetching (headers, body, attachments)
- SMTP sending
- Folder/label operations
- Flag management
- Polling fallback
- OAuth2 and app-password authentication

### 3.2 Microsoft Graph Driver

- OAuth2 with MSAL (authorization code flow + refresh tokens)
- Message listing, reading, sending via Graph API
- Webhook subscriptions for push notifications
- Folder and category operations
- Delta queries for efficient sync
- Attachment handling (inline and regular)
- Batch operations

### 3.3 Gmail API Driver

- OAuth2 with Google auth libraries
- Message listing, reading, sending via Gmail API
- Push notifications via Pub/Sub
- Label operations
- History-based sync
- Attachment handling
- Thread-level operations

---

## Phase 4: Media & Tool Stack

The built-in tools that give the agent its capabilities.

### 4.1 Message Reading Tools

- `message.get_metadata` — header extraction and parsing
- `message.get_body` — body normalization (HTML → markdown/simplified HTML/plain text)
- `message.render_to_image` — visual rendering of email bodies
- `message.get_headers` — raw header access
- HTML sanitization pipeline
- Signature detection and separation
- Quoted content detection and trimming

### 4.2 Attachment Tools

- `attachment.list` — enumerate attachments on a message
- `attachment.get_content` — content extraction per file type:
  - PDF extraction (text + optional page images)
  - Office documents (docx, xlsx, pptx)
  - Images (vision model description + OCR)
  - Audio/video (transcription)
  - CSV/JSON/plain text (direct)
  - Archives (listing)
  - Calendar files (iCal parsing)
- `attachment.preview` — lightweight first-page/thumbnail preview
- `attachment.download_url` — signed URL generation

### 4.3 Interactive Media Tools

- `interactive.detect` — find collaborative resources in message links
- `interactive.read` — fetch content from Google Docs, Sheets, Notion, etc.
- `interactive.act` — perform actions (accept invite, comment, update cell)
- OAuth integration per provider
- Capability detection

### 4.4 Email Action Tools

- `email.reply` / `email.forward` / `email.compose`
- `email.archive` / `email.move` / `email.label` / `email.flag` / `email.delete`
- Draft management (create, update, promote to send, discard)
- Approval gate enforcement on sends

### 4.5 Forced Automation Tools

- `auto.summarize` — message/conversation/attachment summarization
- `auto.extract` — structured data extraction with schema
- `auto.classify` — categorization with confidence scores
- `auto.detect_intent` — intent and urgency detection

### 4.6 Tool Registration System

- MCP server installation and lifecycle management
- Import from external systems (Claude Code, VS Code, OpenClaw configs)
- Tool health monitoring
- Scope-based enablement (global → mailbox → folder → org → contact → conversation)
- Manifest file parsing
- CLI commands (`automailic tools install/list/enable/disable/import`)
- Skill definition and registration

---

## Phase 5: API Layer

The HTTP/WebSocket server that all UI surfaces and plugins talk to.

### 5.1 REST API

- Authentication middleware (local token, OAuth session)
- Mail endpoints (mailboxes, folders, messages, search, send, reply, forward, move, flag, delete)
- Conversation endpoints (list, get, events, chat, approve/deny, explicit automation start)
- Rules endpoints (CRUD, test, explain, bulk)
- Tools endpoints (register, list, enable/disable, test, import)
- Configuration endpoints (setup status, secrets, tenant settings)
- User/profile endpoints
- Rate limiting and request validation

### 5.2 Real-Time Layer

- WebSocket or SSE endpoint for conversation event streaming
- Connection management (auth, per-conversation subscriptions)
- Cross-instance delivery (Redis pub/sub for scaled deployments)
- Reconnection handling (replay missed events on reconnect)
- Typing/thinking indicators

### 5.3 Webhook Receiver

- Endpoints for email provider push notifications (Graph webhooks, Gmail Pub/Sub)
- Signature verification per provider
- Event ingestion → email driver → conversation manager pipeline
- Retry and deduplication

### 5.4 Plugin API

- Context bridge endpoint (given a provider message ID, return conversation context)
- Lightweight session establishment for plugin shells
- CORS configuration for plugin origins

---

## Phase 6: UI Surfaces

### 6.1 Thread Panel Component

- Timeline renderer (event stream → widget tree)
- Shared host package reused by plugin shells and the served config UI
- Widget implementations for each event type:
  - Email cards (received/sent)
  - Chat bubbles (user/agent)
  - Tool call widgets (with status, expandable args/results)
  - Approval request cards (approve/deny/modify actions)
  - Draft artifact cards (edit/copy/send/discard)
  - Reasoning checkpoints (collapsible)
  - System notes
  - Secure input widgets
- Chat input with quick actions
- Explicit "run automation" button and host hooks for view-triggered automation where rules allow it
- Automation mode indicator and toggle
- Real-time event streaming (WebSocket client)
- Responsive layout (narrow sidebar ↔ wide panel)
- Theming (light/dark, host client inheritance)
- Accessibility (keyboard nav, screen reader, reduced motion)

### 6.2 Mail UI (Browser Client)

- Three-column layout (sidebar | message area | thread panel)
- Layout modes (three-column, two-column compact, thread-focused)
- Folder/label sidebar with account selector
- Task/classification navigation alongside classic folders and labels
- Message list (sortable, groupable, paginated)
- Message view (rendered body, attachments, headers)
- Compose/reply window (rich text, attachments)
- Search
- Agent-aware indicators (conversation status badges, pending approval counts)
- Mailbox-as-RAG affordances for task queues, classifications, and agent working sets
- Batch overview (cross-conversation triage)
- Settings panel

### 6.3 Outlook Plugin (Office Add-in)

- Office.js manifest
- Thin shell: backend URL configuration and session establishment
- MSAL popup authentication
- Context bridge: extract current message's Internet Message ID from Office.js API
- Embed thread panel component in taskpane
- Notification badge for pending approvals

### 6.4 Gmail Plugin

- Chrome extension or Google Workspace Add-on (evaluate both)
- Thin shell: backend URL configuration
- Google OAuth for session
- Context bridge: extract current message ID from Gmail DOM or API
- Embed thread panel in sidebar
- Notification badge

### 6.5 Thunderbird Plugin

- WebExtension manifest
- Thin shell architecture
- Context bridge via Thunderbird's `messageDisplay` API
- Embed thread panel in sidebar panel

---

## Phase 7: Setup & Configuration

### 7.1 Setup Agent

- Interactive setup conversation (runs in thread UI)
- Paired setup entry points: CLI quickstart before server start, served config UI after the backend is reachable
- Database detection and initialization
- Email provider OAuth flow orchestration
- Model provider configuration and testing
- Credential storage via secure-input widgets
- First-mailbox sync trigger
- Setup status tracking and resumability

### 7.2 Configuration Agents

- Rule management conversation agent
- Ad-hoc rules base configuration stories: natural-language drafts, structured CRUD, dry-runs, conflict explanation, force-tool policies, automation start policies, rule-driven tool approval/input defaults, and rollback
- Tool/skill registration conversation agent
- Prompt crafting conversation agent
- Agent management (start, stop, inspect, health)

### 7.3 CLI

- `automailic quickstart` — first-time local setup before any server is running
- `automailic serve` / future `stop` — server lifecycle
- `automailic status` — local runtime paths and frame URLs
- `automailic tools` — tool management subcommands
- `automailic rules` — rule management subcommands
- Shared API/CLI/agent rule contract with proposal, dry-run, audit, export, baseline-seed workflows, automation start policies, and rule-driven tool approval/default-input behavior
- `automailic export` / `import` — data portability
- `automailic migrate` — database migration between drivers
- `automailic test-driver` — conformance test runner

### 7.4 Served Config UI

- Standalone config/admin shell served by the backend once available
- Reuse the same shared thread-panel package and Tailwind tokens as the plugin frame
- No email-message context; expose setup, tools, skills, approvals, and tenant-level configuration instead
- Rich rule, tool-call, and approval widgets tuned for compact admin and plugin surfaces, including automation start policies and contextual tool defaults
- Quick navigation to plugin and mail frames for handoff into operational work
- Support secure-input submission, run-now initiation, and resumable setup progress from the browser

---

## Phase 8: Operations & Deployment

### 8.1 Server Packaging

- Docker image (multi-stage build, minimal runtime)
- Platform deploy configs (Railway, Render, Fly.io)
- Helm chart (Kubernetes)
- Systemd unit file
- Environment variable schema and validation
- Baseline rules seed/import packaging and compatibility validation, including wake policies and rule-driven tool approval/default-input bundles

### 8.2 Horizontal Scaling Support

- Stateless API server (session in DB/Redis)
- Agent worker queue (conversation turns as work items)
- Distributed lock backend (Redis or Postgres advisory locks)
- Cross-instance WebSocket delivery (Redis pub/sub)
- Distributed dedupe and idempotency for rule-triggered and force-tool execution, including message-received, user-view, and button-started auto-runs

### 8.3 Observability

- Structured logging (JSON, configurable level)
- Prometheus metrics endpoint
- OpenTelemetry trace export
- Health check endpoints (`/health`, `/ready`)
- Agent performance dashboards (latency, token usage, error rates)
- Rule firing, forced-tool, wake-cause, and approval diagnostics tied to conversation, actor, and resolved tool-default context

### 8.4 Data Management

- Database migrations (schema versioning)
- Backup and restore tooling
- Local → cloud migration utility
- Retention policies (configurable per-tenant)
- Event stream compaction for archived conversations
- Rule baseline export/import, schema evolution, wake-policy preservation, and audit preservation

---

## Phase 9: Library / Embedding Mode

- Embeddable rule authoring contracts, compact rule widgets, wake-policy hooks, and conformance guidance derived from the ad-hoc rules stories

### 9.1 Package Structure

- Core engine as importable library (no server dependency)
- Reference drivers as separate packages
- Thread panel as embeddable web component
- Clear public API surface with typed interfaces, including automation start policies and tool-default overlays
- Versioned interfaces with semver guarantees

### 9.2 Developer Experience

- Documentation for custom driver development
- Conformance test suites runnable against custom drivers
- Example integrations (minimal CRM integration, custom email client)
- Migration utilities between library versions and wake-policy/tool-default contract changes

---

## Dependency Graph

```
Phase 1 (Foundation)
    │
    ▼
Phase 2 (Core Engine) ◀── depends on all of Phase 1
    │
    ├──▶ Phase 3 (Email Drivers) ◀── needs driver interface from 1.4
    │
    ├──▶ Phase 4 (Media & Tools) ◀── needs tool framework from 2.5
    │
    ▼
Phase 5 (API Layer) ◀── needs core engine + drivers + tools
    │
    ▼
Phase 6 (UI Surfaces) ◀── needs API layer
    │
    ▼
Phase 7 (Setup & Config) ◀── needs UI + tools + rules engine
    │
    ▼
Phase 8 (Operations) ◀── needs working system to package
    │
    ▼
Phase 9 (Library Mode) ◀── needs stable interfaces to export
```

**Parallelizable work:**
- Phase 3 drivers can be developed in parallel with each other
- Phase 4 tool categories can be developed in parallel
- Phase 6 UI surfaces can be developed in parallel (once thread panel exists)
- Phase 5 API + Phase 6.1 thread panel can co-develop (they define each other)

---

## Minimum Viable Path

The shortest path to a working local demo:

1. Event schema + SQLite driver (1.1, 1.2)
2. Identity resolution (1.3)
3. One email driver — IMAP/SMTP or Gmail API (3.1 or 3.3)
4. Conversation manager (2.1)
5. Agent runtime with Pydantic AI (2.3)
6. Prompt assembly — basic version (2.4)
7. Email action tools — reply and send (4.4)
8. Message reading tools — get_body (4.1)
9. Minimal REST API (5.1)
10. Thread panel — basic timeline + chat input (6.1)
11. CLI — `automailic init` + `automailic start` (7.3)

This gives you: connect a mailbox, receive an email, agent reads it, agent drafts a reply, user approves in thread panel, email is sent. Everything else builds on top.
