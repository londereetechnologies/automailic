# Agentic Execution Modes

> **Status: partially implemented (as of 2026-06-25).** The default cloud/hosted execution path is
> real. The **local-model execution** and **multi-tier model routing** sections are **DESIGN / planned,
> not yet implemented**. Read those sections as intended architecture, not shipped behaviour.

## Overview

Automailic agents can execute in different runtime environments depending on deployment context, user preferences, and infrastructure constraints. This document describes the supported execution modes, the design considerations for each, and how they interact with the singleton-agent guarantee, the event model, and the user experience.

The core agent logic should remain identical across execution modes. What changes is where inference happens, how state is persisted and synchronized, how events are delivered, and what latency and availability characteristics the user experiences.

## Execution Modes

### Local Execution

The agent runs on the user's own machine, either as a background service or within an application process.

**Characteristics:**

- Model inference may use a local model (Ollama, llama.cpp, vLLM) or call out to a cloud API.
- Persistence is local (SQLite, local Postgres, file store).
- Email access is direct (IMAP polling, local client integration, or API calls from the user's machine).
- The agent is available only while the machine is running and the service is active.
- Latency is low for local models; network-dependent for cloud model calls.
- Privacy is maximized: email content and conversation state never leave the machine unless the user opts into a cloud model.

**Design Considerations:**

- The system must handle graceful shutdown and resume. If the machine sleeps or the process terminates, pending work must be recoverable on restart.
- Email polling intervals should be configurable and power-aware.
- The singleton lock can be a local file lock or process-level mutex.
- The UI may be a local web interface, a desktop app panel, or an email client extension running on the same machine.

**Trade-offs:**

- Full user control and privacy.
- No availability when the machine is off.
- Scaling is limited to one user per instance.
- Local models may be less capable than cloud options.

### Cloud Execution

The agent runs on a hosted backend, either self-hosted or provided as a service.

**Characteristics:**

- Model inference calls cloud APIs or a hosted inference cluster.
- Persistence is a managed database or distributed store.
- Email access is via OAuth-connected APIs (Microsoft Graph, Gmail API) or webhook-driven event delivery.
- The agent is always available regardless of whether the user's device is online.
- Can support multiple users and tenants on shared infrastructure.

**Design Considerations:**

- The singleton lock must be a distributed lock (database advisory lock, Redis lock, lease-based coordination) to prevent duplicate execution across workers.
- Event delivery should be webhook- or queue-driven rather than polling where possible, for lower latency and reduced API quota usage.
- The system must support horizontal scaling: multiple worker processes serving different conversations concurrently while enforcing one-agent-per-conversation.
- Secrets must be stored in a vault or encrypted store, never in conversation state.
- The UI connects to the backend via authenticated API or WebSocket for real-time updates.

**Trade-offs:**

- Always-on availability.
- Multi-tenant scalability.
- Email content transits to and is stored on the server (encryption at rest and in transit required).
- Operational complexity: deployment, monitoring, scaling, secrets management.

### Hybrid Execution

Combinations of the above modes to balance privacy, availability, and capability.

**Examples:**

- Local processing for analysis and draft preparation, with cloud model calls for inference.
- An email client extension as the UI surface, backed by a cloud service for agent execution and persistence.
- Local execution during work hours with a cloud fallback for after-hours automation.
- Local models for routine classification, cloud models for complex reasoning.

**Design Considerations:**

- The system must support configuring different model providers for different tasks or cost tiers.
- State synchronization between local and cloud stores must be well-defined and conflict-resistant.
- The singleton guarantee must hold across execution locations: if the cloud backend is handling a conversation, the local instance must not also start a primary run.
- Failover behavior should be configurable: should the system wait for the primary location to recover, or promote a secondary?

## Execution Lifecycle

Regardless of mode, the agent execution lifecycle follows the same logical structure:

### 1. Event Arrival

A trigger event arrives: new email, user message, approval decision, scheduled wake-up, or external webhook.

### 2. Lock Acquisition

The system attempts to acquire the conversation's singleton lock.

- If acquired, proceed to context assembly.
- If another execution holds the lock, enqueue the event for processing by the active run or wait for the lock to release.

### 3. Context Assembly

The runtime loads the conversation's persisted event stream and projects it into agent-visible turns. It also:

- Resolves the applicable behavior profile from the rules engine.
- Loads the system prompt, tool definitions, and any pre-start hook results.
- Applies incremental context management (summarization, windowing) for long conversations.

### 4. Agent Turn Execution

The agent processes the assembled context:

- Emits reasoning, tool calls, draft artifacts, approval requests, or direct responses.
- Each emission is persisted as a native event before the next step.
- Tool calls are dispatched through the tool gateway with policy gating.
- If a tool call requires approval, execution pauses and the lock may be released until the approval arrives.

### 5. Checkpoint and Release

After completing its current work:

- The agent emits a checkpoint summarizing its state and plan.
- The singleton lock is released.
- The conversation is ready to accept the next trigger event.

### 6. Resume on New Event

When the next event arrives, the cycle repeats from lock acquisition. The persisted state ensures continuity.

## Singleton Enforcement Across Modes

| Mode | Lock Mechanism | Failure Recovery |
|------|---------------|-----------------|
| Local | File lock or process mutex | Lock released on process exit; recovery on restart |
| Cloud | Distributed lock with TTL/lease | Lock auto-expires on worker crash; another worker picks up |
| Hybrid | Distributed lock shared across locations | Lease-based; promotes secondary after timeout |

All modes must ensure:

- At most one primary agent run per conversation at any time.
- Events arriving during an active run are queued, not dropped.
- Crashed or timed-out runs release their lock within a bounded period.
- Subagent execution does not require a separate conversation-level lock; it runs under the primary's lock scope.

## State Synchronization

When execution spans multiple locations (hybrid mode, extension + backend), the system needs a clear state ownership model:

- The persistence driver is the source of truth for conversation events.
- A write-ahead pattern should be used: events are persisted before being acted upon.
- Conflict resolution should favor append-only semantics; concurrent modifications to the same event should not occur if the singleton lock is correctly enforced.
- If offline operation is supported (e.g., local drafts while disconnected from cloud), reconciliation must happen on reconnect with clear conflict surfacing.

## Model Routing

The agent runtime should support routing different operations to different model providers or tiers:

- Classification and triage to fast, cheap models.
- Complex reasoning and generation to capable, slower models.
- Sensitive content processing to local models for privacy.
- Fallback chains: if the primary provider is unavailable, try a secondary.

Model routing configuration should be expressible through the rules engine or behavior profiles so it can vary by tenant, conversation class, or cost policy.

## Resource and Cost Management

### Token Budgets

- Each conversation run should have configurable token limits to prevent runaway costs.
- Long conversations should be summarized or windowed to stay within budget.
- The system should track cumulative cost per conversation, per user, and per tenant.

### Rate Limiting

- Model API calls should respect provider rate limits with backoff and queuing.
- Tool execution should be rate-limited per policy to avoid overwhelming external systems.
- In multi-tenant cloud deployments, per-tenant quotas should prevent noisy-neighbor effects.

### Execution Time Limits

- Each agent turn should have a configurable timeout.
- Long-running tool calls should be bounded and cancellable.
- In extension environments, execution must complete within the host platform's time constraints or be handed off to a backend.

## Observability Per Mode

All execution modes must emit the same observability events into the conversation timeline:

- Lock acquisition and release.
- Model calls with latency and token usage.
- Tool invocations with timing and outcomes.
- Errors, retries, and fallbacks.
- Checkpoint summaries.

The thread view should display these uniformly regardless of where execution happened. If a conversation spans multiple execution locations (e.g., started in an extension, continued on a backend), the timeline should be seamless.

## Security Considerations by Mode

### Local

- Secrets stored in OS keychain or encrypted local config.
- No network exposure unless the user opts into cloud model calls.
- Process isolation from other local applications.

### Cloud

- Secrets in vault or managed secret store; never in environment variables if avoidable.
- mTLS or equivalent for inter-service communication.
- Tenant isolation at the database, queue, and compute layers.
- Encryption at rest for all stored email content and conversation state.

### Hybrid

- Clear boundaries for which secrets live where.
- Synchronization channels must be encrypted and authenticated.
- A compromised local instance must not be able to access other tenants' data on the shared backend.

## UX Considerations by Mode

### Local

- The user should see clear indicators when the agent is active, sleeping, or unavailable.
- Starting and stopping the local service should be simple (system tray, CLI, or auto-start).
- Missed events while offline should be processed on next startup with a summary of what was caught up.

### Cloud

- The UI should stream real-time updates via WebSocket or SSE.
- The user should be able to see that the agent processed messages while they were away.
- Administrative actions (scaling, updates) should not interrupt active conversations.

### Hybrid

- The user should not need to know which execution location is active; the experience should be unified.
- If execution location matters (e.g., privacy), the UI should indicate where processing is happening.
- Failover should be transparent unless it affects capability (e.g., local model is less capable than cloud).